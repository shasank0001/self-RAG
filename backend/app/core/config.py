from functools import lru_cache
from typing import Any, Literal

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "backend/.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = Field(default="self-rag-knowledge-chat", alias="APP_NAME")
    app_env: str = Field(default="development", alias="APP_ENV")
    api_base_url: str = Field(default="http://localhost:8000", alias="API_BASE_URL")
    cors_allowed_origins: str = Field(default="", alias="CORS_ALLOWED_ORIGINS")

    database_url: str = Field(
        default="postgresql+asyncpg://postgres:postgres@localhost:5432/selfrag",
        alias="DATABASE_URL",
    )
    alembic_database_url: str = Field(
        default="postgresql+psycopg://postgres:postgres@localhost:5432/selfrag",
        alias="ALEMBIC_DATABASE_URL",
    )

    operator_clerk_user_ids: str = Field(default="", alias="OPERATOR_CLERK_USER_IDS")
    auth_provider: str = Field(default="", alias="AUTH_PROVIDER")
    local_auth_jwt_secret: str = Field(default="", alias="LOCAL_AUTH_JWT_SECRET")
    local_auth_jwt_ttl_seconds: int = Field(default=60 * 60 * 24 * 7, alias="LOCAL_AUTH_JWT_TTL_SECONDS", ge=300)

    oidc_issuer: str = Field(default="", alias="OIDC_ISSUER")
    oidc_jwks_url: str = Field(default="", alias="OIDC_JWKS_URL")
    oidc_audience: str = Field(default="", alias="OIDC_AUDIENCE")

    clerk_issuer: str = Field(default="", alias="CLERK_ISSUER")
    clerk_jwks_url: str = Field(default="", alias="CLERK_JWKS_URL")
    clerk_audience: str = Field(default="", alias="CLERK_AUDIENCE")
    clerk_secret_key: str = Field(default="", alias="CLERK_SECRET_KEY")
    clerk_publishable_key: str = Field(default="", alias="CLERK_PUBLISHABLE_KEY")
    clerk_webhook_secret: str = Field(default="", alias="CLERK_WEBHOOK_SECRET")

    pinecone_api_key: str = Field(default="", alias="PINECONE_API_KEY")
    pinecone_index_name: str = Field(
        default="self-rag-knowledge-chat",
        validation_alias=AliasChoices("PINECONE_INDEX_NAME", "PINECONE_INDEX"),
    )
    pinecone_region: str = Field(
        default="us-east-1",
        validation_alias=AliasChoices("PINECONE_REGION", "PINECONE_ENVIRONMENT"),
    )
    pinecone_host: str = Field(default="", alias="PINECONE_HOST")

    llm_provider: str = Field(default="", alias="LLM_PROVIDER")
    llm_model: str = Field(default="", alias="LLM_MODEL")
    embedding_provider: str = Field(default="", alias="EMBEDDING_PROVIDER")
    embedding_model: str = Field(default="", alias="EMBEDDING_MODEL")
    embedding_dimensions: int | None = Field(default=None, alias="EMBEDDING_DIMENSIONS")
    vector_index_backend: str = Field(default="pgvector", alias="VECTOR_INDEX_BACKEND")

    redis_url: str = Field(default="", alias="REDIS_URL")
    celery_broker_url: str = Field(default="", alias="CELERY_BROKER_URL")
    celery_result_backend: str = Field(default="", alias="CELERY_RESULT_BACKEND")
    ingestion_worker_mode: str = Field(default="auto", alias="INGESTION_WORKER_MODE")
    storage_backend: str = Field(default="local", alias="STORAGE_BACKEND")
    s3_endpoint_url: str = Field(default="", alias="S3_ENDPOINT_URL")
    s3_bucket: str = Field(default="", alias="S3_BUCKET")
    s3_region: str = Field(default="us-east-1", alias="S3_REGION")
    s3_access_key_id: str = Field(default="", alias="S3_ACCESS_KEY_ID")
    s3_secret_access_key: str = Field(default="", alias="S3_SECRET_ACCESS_KEY")
    s3_key_prefix: str = Field(default="uploads", alias="S3_KEY_PREFIX")
    s3_force_path_style: bool = Field(default=True, alias="S3_FORCE_PATH_STYLE")

    connector_encryption_key: str = Field(default="", alias="CONNECTOR_ENCRYPTION_KEY")
    connector_sync_poll_minutes: int = Field(default=15, alias="CONNECTOR_SYNC_POLL_MINUTES", ge=1)
    connector_web_max_pages: int = Field(default=25, alias="CONNECTOR_WEB_MAX_PAGES", ge=1, le=200)
    local_folder_connector_roots: str = Field(default="", alias="LOCAL_FOLDER_CONNECTOR_ROOTS")
    google_oauth_client_id: str = Field(default="", alias="GOOGLE_OAUTH_CLIENT_ID")
    google_oauth_client_secret: str = Field(default="", alias="GOOGLE_OAUTH_CLIENT_SECRET")
    notion_oauth_client_id: str = Field(default="", alias="NOTION_OAUTH_CLIENT_ID")
    notion_oauth_client_secret: str = Field(default="", alias="NOTION_OAUTH_CLIENT_SECRET")
    oauth_redirect_base_url: str = Field(default="", alias="OAUTH_REDIRECT_BASE_URL")
    frontend_base_url: str = Field(default="http://localhost:5173", alias="FRONTEND_BASE_URL")
    a2a_allowed_internal_hosts: str = Field(default="", alias="A2A_ALLOWED_INTERNAL_HOSTS")

    pipeline_config_path: str = Field(default="config.yaml", alias="PIPELINE_CONFIG_PATH")

    openai_api_key: str = Field(default="", alias="OPENAI_API_KEY")
    openai_base_url: str = Field(default="https://api.openai.com/v1", alias="OPENAI_BASE_URL")
    openrouter_api_key: str = Field(default="", alias="OPENROUTER_API_KEY")
    openrouter_base_url: str = Field(default="https://openrouter.ai/api/v1", alias="OPENROUTER_BASE_URL")
    anthropic_api_key: str = Field(default="", alias="ANTHROPIC_API_KEY")
    anthropic_base_url: str = Field(default="https://api.anthropic.com", alias="ANTHROPIC_BASE_URL")
    gemini_api_key: str = Field(default="", alias="GEMINI_API_KEY")
    gemini_base_url: str = Field(
        default="https://generativelanguage.googleapis.com/v1beta",
        alias="GEMINI_BASE_URL",
    )
    openai_compatible_api_key: str = Field(default="", alias="OPENAI_COMPATIBLE_API_KEY")
    openai_compatible_base_url: str = Field(
        default="http://localhost:8001/v1",
        alias="OPENAI_COMPATIBLE_BASE_URL",
    )
    cerebras_api_key: str = Field(default="", alias="CEREBRAS_API_KEY")
    cerebras_base_url: str = Field(default="https://api.cerebras.ai/v1", alias="CEREBRAS_BASE_URL")
    ollama_base_url: str = Field(default="http://localhost:11434", alias="OLLAMA_BASE_URL")
    cohere_api_key: str = Field(default="", alias="COHERE_API_KEY")
    jina_api_key: str = Field(default="", alias="JINA_API_KEY")
    reranker_provider: str = Field(default="", alias="RERANKER_PROVIDER")
    reranker_model: str = Field(default="", alias="RERANKER_MODEL")

    chunk_size: int = Field(default=1000, alias="CHUNK_SIZE")
    chunk_overlap: int = Field(default=200, alias="CHUNK_OVERLAP")
    child_chunk_tokens: int = Field(default=300, alias="CHILD_CHUNK_TOKENS", ge=32)
    child_chunk_overlap_tokens: int = Field(default=40, alias="CHILD_CHUNK_OVERLAP_TOKENS", ge=0)
    parent_chunk_tokens: int = Field(default=1050, alias="PARENT_CHUNK_TOKENS", ge=128)
    ingestion_batch_size: int = Field(default=32, alias="INGESTION_BATCH_SIZE")
    ingestion_max_attempts: int = Field(default=3, alias="INGESTION_MAX_ATTEMPTS")
    ingestion_retry_backoff_seconds: int = Field(default=5, alias="INGESTION_RETRY_BACKOFF_SECONDS")
    ingestion_recovery_timeout_seconds: int = Field(default=300, alias="INGESTION_RECOVERY_TIMEOUT_SECONDS", ge=1)
    upload_max_mb: int = Field(default=15, alias="UPLOAD_MAX_MB")
    ingestion_storage_dir: str = Field(default="data/uploads", alias="INGESTION_STORAGE_DIR")
    document_parser_backend: Literal["auto", "builtin", "docling", "markitdown"] = Field(
        default="auto",
        alias="DOCUMENT_PARSER_BACKEND",
    )
    pdf_ocr_enabled: bool = Field(default=False, alias="PDF_OCR_ENABLED")
    contextual_retrieval_enabled: bool = Field(default=False, alias="CONTEXTUAL_RETRIEVAL_ENABLED")

    chat_stream_heartbeat_interval_ms: int = Field(default=10000, alias="CHAT_STREAM_HEARTBEAT_INTERVAL_MS")

    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    otel_exporter_otlp_endpoint: str = Field(default="", alias="OTEL_EXPORTER_OTLP_ENDPOINT")
    otel_service_name: str = Field(default="self-rag-backend", alias="OTEL_SERVICE_NAME")
    otel_tracing_enabled: bool = Field(default=True, alias="OTEL_TRACING_ENABLED")

    prometheus_enabled: bool = Field(default=True, alias="PROMETHEUS_ENABLED")
    model_pricing_config: str = Field(default="config/model_pricing.yaml", alias="MODEL_PRICING_CONFIG")

    rate_limit_rps: float = Field(default=20.0, alias="RATE_LIMIT_RPS")
    rate_limit_burst: int = Field(default=120, alias="RATE_LIMIT_BURST")
    rate_limit_enabled: bool = Field(default=True, alias="RATE_LIMIT_ENABLED")
    rate_limit_max_buckets: int = Field(default=10_000, alias="RATE_LIMIT_MAX_BUCKETS", ge=100)
    rate_limit_use_redis: bool = Field(default=True, alias="RATE_LIMIT_USE_REDIS")
    trusted_proxy_ips: str = Field(default="", alias="TRUSTED_PROXY_IPS")
    request_body_limit_bytes: int = Field(default=2_097_152, alias="REQUEST_BODY_LIMIT_BYTES")

    @property
    def resolved_auth_provider(self) -> Literal["local", "oidc", "clerk"]:
        explicit = self.auth_provider.strip().lower()
        if explicit in {"local", "oidc", "clerk"}:
            return explicit  # type: ignore[return-value]
        if self.clerk_issuer.strip() or self.clerk_jwks_url.strip():
            return "clerk"
        if self.oidc_issuer.strip() or self.oidc_jwks_url.strip():
            return "oidc"
        return "local"

    @field_validator("auth_provider")
    @classmethod
    def validate_auth_provider(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized and normalized not in {"local", "oidc", "clerk"}:
            raise ValueError("AUTH_PROVIDER must be one of: local, oidc, clerk")
        return normalized

    @field_validator("embedding_dimensions", mode="before")
    @classmethod
    def empty_str_to_none_for_embedding_dimensions(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @property
    def resolved_celery_broker_url(self) -> str:
        return self.celery_broker_url or self.redis_url

    @property
    def resolved_celery_result_backend(self) -> str:
        return self.celery_result_backend or self.resolved_celery_broker_url

    @model_validator(mode="after")
    def default_a2a_internal_hosts_for_local_dev(self) -> "Settings":
        if "a2a_allowed_internal_hosts" not in self.model_fields_set:
            if self.app_env.strip().lower() in {"development", "dev", "local", "test"}:
                self.a2a_allowed_internal_hosts = "companion-agent"
        return self

    @field_validator("alembic_database_url")
    @classmethod
    def use_installed_postgres_driver(cls, value: str) -> str:
        # Preserve .env files copied before the explicit psycopg driver default.
        if value.startswith("postgresql://"):
            return value.replace("postgresql://", "postgresql+psycopg://", 1)
        if value.startswith("postgres://"):
            return value.replace("postgres://", "postgresql+psycopg://", 1)
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
