from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.config import Settings, get_settings


class LLMNodeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str
    model: str


class LLMTimeoutConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default: int = 12000
    generation: int = 25000


class LLMRetryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transient_max: int = 1


class LLMConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fallback_chain: list[str] = Field(default_factory=lambda: ["openrouter"])
    fallback_models: dict[str, str] = Field(
        default_factory=lambda: {
            "openrouter": "openai/gpt-5.4-mini",
        }
    )
    nodes: dict[str, LLMNodeConfig] = Field(
        default_factory=lambda: {
            "retrieval_decision": LLMNodeConfig(provider="openrouter", model="openai/gpt-5.4-mini"),
            "relevance_grader": LLMNodeConfig(provider="openrouter", model="openai/gpt-5.4-mini"),
            "query_rewriter": LLMNodeConfig(provider="openrouter", model="openai/gpt-5.4-mini"),
            "answer_generator": LLMNodeConfig(provider="openrouter", model="openai/gpt-5.4-mini"),
            "hallucination_grader": LLMNodeConfig(provider="openrouter", model="openai/gpt-5.4-mini"),
        }
    )
    timeouts_ms: LLMTimeoutConfig = Field(default_factory=LLMTimeoutConfig)
    retries: LLMRetryConfig = Field(default_factory=LLMRetryConfig)

    @model_validator(mode="after")
    def _validate_nodes(self) -> LLMConfig:
        if not self.fallback_chain:
            raise ValueError("llm.fallback_chain must include at least one provider")

        required_nodes = {
            "retrieval_decision",
            "relevance_grader",
            "query_rewriter",
            "answer_generator",
            "hallucination_grader",
        }
        missing = required_nodes.difference(self.nodes.keys())
        if missing:
            raise ValueError(f"llm.nodes missing required entries: {', '.join(sorted(missing))}")
        return self


class RetrievalConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    top_k_per_namespace: int = 5
    merged_top_n: int = 10
    hybrid_enabled: bool = True
    rrf_k: int = 60
    parent_expansion_enabled: bool = True
    sibling_window: int = Field(default=1, ge=0, le=5)
    reranker_enabled: bool = True
    reranker_provider: Literal["none", "lexical", "cohere", "jina", "onnx", "flashrank"] = "onnx"
    reranker_model: str = "ms-marco-MiniLM-L-12-v2"
    reranker_top_n: int = 8


class PipelineConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_verification_mode: Literal["fast", "balanced", "strict"] = "balanced"
    rewrite_max_attempts: int = 3
    hallucination_max_retries: int = 2
    relevance_threshold: float = 0.5
    rerank_short_circuit_enabled: bool = True
    rerank_short_circuit_threshold: float = Field(default=0.80, ge=0.0, le=1.0)
    rerank_short_circuit_single_threshold: float = Field(default=0.85, ge=0.0, le=1.0)
    rerank_short_circuit_min_hits: int = Field(default=2, ge=1)
    node_timeout_ms: int = 30000
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)


class EmbeddingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    active_provider: str = "openrouter"
    active_model: str = "openai/text-embedding-3-small"
    dimensions: int = 1536
    enforce_ingest_alignment: bool = True


class PromptNodeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    version: str
    path: str


class PromptConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    nodes: dict[str, PromptNodeConfig] = Field(
        default_factory=lambda: {
            "retrieval_decision": PromptNodeConfig(
                id="retrieval_decision",
                version="v2",
                path="templates/retrieval_decision/v2.txt",
            ),
            "relevance_grader": PromptNodeConfig(
                id="relevance_grader",
                version="v1",
                path="templates/relevance_grader/v1.txt",
            ),
            "query_rewriter": PromptNodeConfig(
                id="query_rewriter",
                version="v1",
                path="templates/query_rewriter/v1.txt",
            ),
            "answer_generator": PromptNodeConfig(
                id="answer_generator",
                version="v2",
                path="templates/answer_generator/v2.txt",
            ),
            "answer_generator_parametric": PromptNodeConfig(
                id="answer_generator_parametric",
                version="v1",
                path="templates/answer_generator_parametric/v1.txt",
            ),
            "hallucination_grader": PromptNodeConfig(
                id="hallucination_grader",
                version="v1",
                path="templates/hallucination_grader/v1.txt",
            ),
        }
    )


class SelfRagConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    llm: LLMConfig = Field(default_factory=LLMConfig)
    pipeline: PipelineConfig = Field(default_factory=PipelineConfig)
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    prompts: PromptConfig = Field(default_factory=PromptConfig)


DEFAULT_LLM_MODELS: dict[str, str] = {
    "openrouter": "openai/gpt-5.4-mini",
    "openai": "gpt-4o-mini",
    "anthropic": "claude-3-5-haiku-latest",
    "gemini": "gemini-2.5-flash",
    "cerebras": "llama-3.3-70b",
    "ollama": "llama3.2",
    "openai_compatible": "default",
}

DEFAULT_EMBEDDING_SPECS: dict[str, tuple[str, int]] = {
    "openrouter": ("openai/text-embedding-3-small", 1536),
    "openai": ("text-embedding-3-small", 1536),
    "ollama": ("nomic-embed-text", 768),
    "fastembed": ("BAAI/bge-base-en-v1.5", 768),
    "deterministic": ("deterministic-v1", 1536),
    "deterministic_test": ("deterministic-v1", 1536),
}

DEFAULT_RERANKER_MODELS: dict[str, str] = {
    "cohere": "rerank-english-v3.0",
    "jina": "jina-reranker-v2-base-multilingual",
    "onnx": "ms-marco-MiniLM-L-12-v2",
    "flashrank": "ms-marco-MiniLM-L-12-v2",
    "lexical": "lexical",
    "none": "none",
}

_DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434"
_DEFAULT_OPENAI_COMPATIBLE_BASE_URL = "http://localhost:8001/v1"


def _has_custom_ollama_url(settings: Settings) -> bool:
    configured = settings.ollama_base_url.strip().rstrip("/")
    return bool(configured) and configured != _DEFAULT_OLLAMA_BASE_URL


def _has_custom_openai_compatible_url(settings: Settings) -> bool:
    configured = settings.openai_compatible_base_url.strip().rstrip("/")
    return bool(configured) and configured != _DEFAULT_OPENAI_COMPATIBLE_BASE_URL


def _apply_env_overrides(config: SelfRagConfig, settings: Settings) -> SelfRagConfig:
    explicit_llm_provider = settings.llm_provider.strip().lower()
    explicit_llm_model = settings.llm_model.strip()

    target_llm_provider: str | None = explicit_llm_provider or None
    if target_llm_provider is None and not settings.openrouter_api_key.strip():
        if settings.openai_api_key.strip():
            target_llm_provider = "openai"
        elif settings.anthropic_api_key.strip():
            target_llm_provider = "anthropic"
        elif settings.gemini_api_key.strip():
            target_llm_provider = "gemini"
        elif settings.cerebras_api_key.strip():
            target_llm_provider = "cerebras"
        elif settings.openai_compatible_api_key.strip() or _has_custom_openai_compatible_url(settings):
            target_llm_provider = "openai_compatible"
        elif _has_custom_ollama_url(settings):
            target_llm_provider = "ollama"

    if target_llm_provider or explicit_llm_model:
        base_provider = config.llm.fallback_chain[0]
        provider = target_llm_provider or base_provider
        if explicit_llm_model:
            model = explicit_llm_model
        elif provider == base_provider:
            model = config.llm.fallback_models.get(provider, DEFAULT_LLM_MODELS.get(provider, "gpt-4o-mini"))
        else:
            model = config.llm.fallback_models.get(provider) or DEFAULT_LLM_MODELS.get(provider, "gpt-4o-mini")

        config.llm.nodes = {
            node_name: LLMNodeConfig(provider=provider, model=model)
            for node_name in config.llm.nodes
        }
        config.llm.fallback_chain = [provider]
        config.llm.fallback_models = {**config.llm.fallback_models, provider: model}

    explicit_emb_provider = settings.embedding_provider.strip().lower()
    explicit_emb_model = settings.embedding_model.strip()
    explicit_emb_dims = settings.embedding_dimensions

    base_emb_provider = config.embedding.active_provider.strip().lower()
    target_emb_provider: str | None = explicit_emb_provider or None
    if target_emb_provider is None and not settings.openrouter_api_key.strip():
        if settings.openai_api_key.strip():
            target_emb_provider = "openai"
        elif _has_custom_ollama_url(settings):
            target_emb_provider = "ollama"

    if target_emb_provider:
        config.embedding.active_provider = target_emb_provider
        if not explicit_emb_model and target_emb_provider != base_emb_provider:
            default_model, default_dims = DEFAULT_EMBEDDING_SPECS.get(
                target_emb_provider,
                (config.embedding.active_model, config.embedding.dimensions),
            )
            config.embedding.active_model = default_model
            if explicit_emb_dims is None:
                config.embedding.dimensions = default_dims

    if explicit_emb_model:
        config.embedding.active_model = explicit_emb_model
    if explicit_emb_dims is not None:
        config.embedding.dimensions = explicit_emb_dims

    explicit_reranker_provider = settings.reranker_provider.strip().lower()
    explicit_reranker_model = settings.reranker_model.strip()
    if explicit_reranker_provider:
        allowed_rerankers = {"none", "lexical", "cohere", "jina", "onnx", "flashrank"}
        if explicit_reranker_provider not in allowed_rerankers:
            raise ValueError(
                f"RERANKER_PROVIDER must be one of: {', '.join(sorted(allowed_rerankers))}"
            )
        prev_provider = config.pipeline.retrieval.reranker_provider
        config.pipeline.retrieval.reranker_provider = explicit_reranker_provider  # type: ignore[assignment]
        config.pipeline.retrieval.reranker_enabled = explicit_reranker_provider != "none"
        if not explicit_reranker_model and explicit_reranker_provider != prev_provider:
            config.pipeline.retrieval.reranker_model = DEFAULT_RERANKER_MODELS.get(
                explicit_reranker_provider,
                config.pipeline.retrieval.reranker_model,
            )
    if explicit_reranker_model:
        config.pipeline.retrieval.reranker_model = explicit_reranker_model

    return config


def _resolve_pipeline_config_path(settings: Settings) -> Path:
    configured_path = Path(settings.pipeline_config_path)
    if configured_path.is_absolute():
        return configured_path
    backend_root = Path(__file__).resolve().parents[2]
    return (backend_root / configured_path).resolve()


def load_pipeline_config(settings: Settings | None = None) -> SelfRagConfig:
    settings = settings or get_settings()
    config_path = _resolve_pipeline_config_path(settings)

    if not config_path.exists():
        return _apply_env_overrides(SelfRagConfig(), settings)

    loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if loaded is None:
        loaded = {}
    if not isinstance(loaded, dict):
        raise ValueError("config.yaml root must be a mapping")

    config = SelfRagConfig.model_validate(loaded)
    return _apply_env_overrides(config, settings)


@lru_cache
def get_pipeline_config() -> SelfRagConfig:
    return load_pipeline_config()
