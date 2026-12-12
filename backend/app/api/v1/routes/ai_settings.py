from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.core.config import get_settings
from app.core.errors import BadRequestError, ForbiddenError
from app.db.session import get_db_session
from app.models.ai_settings import AIProviderSettings
from app.models.user import User
from app.pipeline.graph import clear_graph_runtime_cache
from app.services.ai_settings import (
    ALLOWED_EMBEDDING_PROVIDERS,
    ALLOWED_LLM_PROVIDERS,
    ALLOWED_RERANKER_PROVIDERS,
    ALLOWED_VERIFICATION_MODES,
    API_KEY_PROVIDERS,
    apply_ai_settings_record,
    build_key_presence_flags,
    decrypt_stored_api_keys,
    encrypt_api_keys_dict,
    get_ai_settings_record,
    validate_provider_base_url,
)
from app.services.authorization import require_workspace_member
from app.services.workspaces import audit

router = APIRouter(prefix="/settings/ai", tags=["ai-settings"])


class AISettingsResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    scope: Literal["personal", "workspace"]
    workspace_id: UUID | None = None
    can_manage: bool = True

    llm_provider: str | None = None
    llm_model: str | None = None
    llm_base_url: str | None = None

    embedding_provider: str | None = None
    embedding_model: str | None = None
    embedding_dimensions: int | None = None

    reranker_provider: str | None = None
    reranker_model: str | None = None

    default_verification_mode: Literal["fast", "balanced", "strict"] = "balanced"
    retrieval_top_k: int | None = None

    # Effective runtime values after merging DB overrides with env/config.yaml defaults
    effective_llm_provider: str
    effective_llm_model: str
    effective_embedding_provider: str
    effective_embedding_model: str
    effective_embedding_dimensions: int
    effective_reranker_provider: str
    effective_reranker_model: str
    effective_retrieval_top_k: int

    # Masked presence booleans ONLY — plaintext API keys are NEVER returned
    configured_keys: dict[str, bool] = Field(default_factory=dict)
    env_keys: dict[str, bool] = Field(default_factory=dict)
    updated_at: datetime | None = None


class AISettingsUpdateRequest(BaseModel):
    llm_provider: str | None = Field(default=None, max_length=64)
    llm_model: str | None = Field(default=None, max_length=160)
    llm_base_url: str | None = Field(default=None, max_length=512)

    embedding_provider: str | None = Field(default=None, max_length=64)
    embedding_model: str | None = Field(default=None, max_length=160)
    embedding_dimensions: int | None = Field(default=None, ge=32, le=4096)

    reranker_provider: str | None = Field(default=None, max_length=32)
    reranker_model: str | None = Field(default=None, max_length=160)

    default_verification_mode: Literal["fast", "balanced", "strict"] | None = None
    retrieval_top_k: int | None = Field(default=None, ge=1, le=50)

    # Provider -> API key string. Omit provider to preserve existing; pass "" to clear.
    api_keys: dict[str, str] | None = None


def _normalize_optional(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _build_response(
    record: AIProviderSettings | None,
    *,
    workspace_id: UUID | None,
    can_manage: bool,
) -> AISettingsResponse:
    base_settings = get_settings()
    _, effective_config, _ = apply_ai_settings_record(record, base_settings=base_settings)
    stored_keys = decrypt_stored_api_keys(record, settings=base_settings)
    configured_keys, env_keys = build_key_presence_flags(stored_keys, settings=base_settings)
    active_node = effective_config.llm.nodes["answer_generator"]
    return AISettingsResponse(
        scope="workspace" if workspace_id is not None else "personal",
        workspace_id=workspace_id,
        can_manage=can_manage,
        llm_provider=record.llm_provider if record else None,
        llm_model=record.llm_model if record else None,
        llm_base_url=record.llm_base_url if record else None,
        embedding_provider=record.embedding_provider if record else None,
        embedding_model=record.embedding_model if record else None,
        embedding_dimensions=record.embedding_dimensions if record else None,
        reranker_provider=record.reranker_provider if record else None,
        reranker_model=record.reranker_model if record else None,
        default_verification_mode=(
            record.default_verification_mode  # type: ignore[arg-type]
            if record and record.default_verification_mode in ALLOWED_VERIFICATION_MODES
            else effective_config.pipeline.default_verification_mode
        ),
        retrieval_top_k=record.retrieval_top_k if record else None,
        effective_llm_provider=active_node.provider,
        effective_llm_model=active_node.model,
        effective_embedding_provider=effective_config.embedding.active_provider,
        effective_embedding_model=effective_config.embedding.active_model,
        effective_embedding_dimensions=effective_config.embedding.dimensions,
        effective_reranker_provider=effective_config.pipeline.retrieval.reranker_provider,
        effective_reranker_model=effective_config.pipeline.retrieval.reranker_model,
        effective_retrieval_top_k=effective_config.pipeline.retrieval.top_k_per_namespace,
        configured_keys=configured_keys,
        env_keys=env_keys,
        updated_at=record.updated_at if record else None,
    )


@router.get("", response_model=AISettingsResponse)
async def get_ai_settings(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> AISettingsResponse:
    can_manage = True
    if workspace_id is not None:
        member = await require_workspace_member(session, workspace_id, current_user.id)
        can_manage = member.role in {"owner", "admin"}

    record = await get_ai_settings_record(
        session,
        user_id=current_user.id,
        workspace_id=workspace_id,
    )
    return _build_response(record, workspace_id=workspace_id, can_manage=can_manage)


@router.put("", response_model=AISettingsResponse)
async def update_ai_settings(
    payload: AISettingsUpdateRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    workspace_id: UUID | None = Header(default=None, alias="X-Workspace-ID"),
) -> AISettingsResponse:
    if workspace_id is not None:
        member = await require_workspace_member(session, workspace_id, current_user.id)
        if member.role not in {"owner", "admin"}:
            raise ForbiddenError(message="Only workspace owners and admins can update AI provider settings.")

    fields = payload.model_fields_set
    llm_provider = _normalize_optional(payload.llm_provider)
    if llm_provider is not None:
        llm_provider = llm_provider.lower()
        if llm_provider not in ALLOWED_LLM_PROVIDERS:
            raise BadRequestError(
                code="invalid_llm_provider",
                message=f"Unsupported LLM provider. Allowed: {', '.join(sorted(ALLOWED_LLM_PROVIDERS))}",
            )

    embedding_provider = _normalize_optional(payload.embedding_provider)
    if embedding_provider is not None:
        embedding_provider = embedding_provider.lower()
        if embedding_provider not in ALLOWED_EMBEDDING_PROVIDERS:
            raise BadRequestError(
                code="invalid_embedding_provider",
                message=f"Unsupported embedding provider. Allowed: {', '.join(sorted(ALLOWED_EMBEDDING_PROVIDERS))}",
            )

    reranker_provider = _normalize_optional(payload.reranker_provider)
    if reranker_provider is not None:
        reranker_provider = reranker_provider.lower()
        if reranker_provider not in ALLOWED_RERANKER_PROVIDERS:
            raise BadRequestError(
                code="invalid_reranker_provider",
                message=f"Unsupported reranker provider. Allowed: {', '.join(sorted(ALLOWED_RERANKER_PROVIDERS))}",
            )

    record = await get_ai_settings_record(
        session,
        user_id=current_user.id,
        workspace_id=workspace_id,
    )

    effective_provider = (
        llm_provider
        if "llm_provider" in fields
        else (record.llm_provider if record is not None else None)
    )
    validated_base_url = (
        validate_provider_base_url(
            payload.llm_base_url,
            provider=effective_provider,
            settings=get_settings(),
        )
        if "llm_base_url" in fields
        else None
    )

    if record is None:
        record = AIProviderSettings(
            user_id=current_user.id,
            workspace_id=workspace_id,
            default_verification_mode="balanced",
        )
        session.add(record)

    if "llm_provider" in fields:
        record.llm_provider = llm_provider
    if "llm_model" in fields:
        record.llm_model = _normalize_optional(payload.llm_model)
    if "llm_base_url" in fields:
        record.llm_base_url = validated_base_url
    if "embedding_provider" in fields:
        record.embedding_provider = embedding_provider
    if "embedding_model" in fields:
        record.embedding_model = _normalize_optional(payload.embedding_model)
    if "embedding_dimensions" in fields:
        record.embedding_dimensions = payload.embedding_dimensions
    if "reranker_provider" in fields:
        record.reranker_provider = reranker_provider
    if "reranker_model" in fields:
        record.reranker_model = _normalize_optional(payload.reranker_model)
    if "default_verification_mode" in fields and payload.default_verification_mode is not None:
        record.default_verification_mode = payload.default_verification_mode
    if "retrieval_top_k" in fields:
        record.retrieval_top_k = payload.retrieval_top_k

    updated_key_providers: list[str] = []
    if payload.api_keys is not None:
        settings = get_settings()
        merged_keys = decrypt_stored_api_keys(record, settings=settings)
        for raw_provider, raw_value in payload.api_keys.items():
            key_name = raw_provider.strip().lower()
            if key_name not in API_KEY_PROVIDERS:
                raise BadRequestError(
                    code="invalid_api_key_provider",
                    message=f"Unsupported API key provider: {raw_provider}",
                )
            trimmed = raw_value.strip()
            if not trimmed:
                merged_keys.pop(key_name, None)
            else:
                merged_keys[key_name] = trimmed
            updated_key_providers.append(key_name)
        record.encrypted_api_keys_json = encrypt_api_keys_dict(merged_keys, settings=settings)

    record.updated_by = current_user.id
    record.updated_at = datetime.now(UTC)
    await session.flush()

    if workspace_id is not None:
        audit(
            session,
            workspace_id=workspace_id,
            actor_id=current_user.id,
            action="ai_settings.updated",
            resource_type="ai_provider_settings",
            resource_id=record.id,
            llm_provider=record.llm_provider,
            llm_model=record.llm_model,
            reranker_provider=record.reranker_provider,
            default_verification_mode=record.default_verification_mode,
            retrieval_top_k=record.retrieval_top_k,
            updated_key_providers=sorted(updated_key_providers),
        )

    await session.commit()
    await session.refresh(record)
    clear_graph_runtime_cache()
    return _build_response(record, workspace_id=workspace_id, can_manage=True)
