from __future__ import annotations

import asyncio
import logging
from math import sqrt
import re
from typing import Any
from uuid import UUID

from pgvector.sqlalchemy import Vector
from sqlalchemy import cast as sa_cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.models.memory_and_digest import MemoryKind, UserMemory

logger = logging.getLogger(__name__)
_BACKGROUND_MEMORY_TASKS: set[asyncio.Task[object]] = set()

_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")
_SECRET_PATTERNS = re.compile(
    r"(sk-[a-zA-Z0-9_-]{16,}|srk_[a-zA-Z0-9_-]{12,}|ntn_[a-zA-Z0-9_-]{12,}|"
    r"ya29\.[a-zA-Z0-9._-]+|AKIA[0-9A-Z]{16}|gh[pousr]_[a-zA-Z0-9]{20,}|"
    r"github_pat_[a-zA-Z0-9_]{20,}|xox[baprs]-[a-zA-Z0-9-]+|"
    r"eyJ[a-zA-Z0-9_-]{10,}\.eyJ[a-zA-Z0-9_-]{10,}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"bearer\s+[a-zA-Z0-9._-]{16,}|(?:password|api[_-]?key|secret|token|client_secret)\s*[:=])",
    re.IGNORECASE,
)
_PREFERENCE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bremember\s+that\s+(.{8,240})", re.IGNORECASE),
    re.compile(r"\b(i\s+prefer\s+.{6,200})", re.IGNORECASE),
    re.compile(r"\b(always\s+(?:answer|respond|format|use|include|keep)\s+.{6,200})", re.IGNORECASE),
    re.compile(r"\b(we\s+use\s+.{6,200})", re.IGNORECASE),
    re.compile(r"\b(our\s+(?:stack|database|backend|frontend|team|infra|primary\s+\w+)\s+(?:is|uses)\s+.{4,200})", re.IGNORECASE),
)


def contains_secret_like_content(text: str) -> bool:
    return bool(_SECRET_PATTERNS.search(text or ""))


def _cosine_similarity(left: list[float], right: list[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    numerator = sum(a * b for a, b in zip(left, right, strict=True))
    left_norm = sqrt(sum(a * a for a in left))
    right_norm = sqrt(sum(b * b for b in right))
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    return max(0.0, numerator / (left_norm * right_norm))


async def compute_memory_embedding(
    text: str,
    *,
    settings: Settings | None = None,
    embedding_provider: Any | None = None,
) -> list[float] | None:
    """Compute a pgvector embedding for a memory string, returning None cleanly when offline."""
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    import httpx

    from app.core.pipeline_config import get_pipeline_config, load_pipeline_config
    from app.services.ingestion.embeddings import build_embedding_provider_from_values
    from app.services.ingestion.errors import ExternalDependencyError

    provider = embedding_provider
    if provider is None:
        resolved = settings or get_settings()
        emb_cfg = (
            load_pipeline_config(resolved).embedding
            if settings is not None
            else get_pipeline_config().embedding
        )
        provider_name = (emb_cfg.active_provider or "").lower()
        if provider_name == "openai" and not resolved.openai_api_key:
            return None
        if provider_name == "openrouter" and not resolved.openrouter_api_key:
            return None
        if provider_name == "ollama" and not resolved.ollama_base_url:
            return None
        provider = build_embedding_provider_from_values(
            provider_name=provider_name,
            model_name=emb_cfg.active_model,
            dimensions=emb_cfg.dimensions,
            settings=resolved,
        )
    try:
        vectors = await provider.embed([cleaned])
    except (ExternalDependencyError, httpx.HTTPError, OSError, TimeoutError, ValueError) as exc:
        logger.warning("Memory embedding unavailable (%s); continuing without vector", exc)
        return None
    if vectors and isinstance(vectors[0], list) and vectors[0]:
        return [float(v) for v in vectors[0]]
    return None


def extract_candidate_memories(
    *,
    user_message: str,
    assistant_answer: str = "",
) -> list[tuple[MemoryKind, str]]:
    """Extract safe semantic preferences/facts from a completed user turn."""
    _ = assistant_answer
    text = (user_message or "").strip()
    if not text or contains_secret_like_content(text):
        return []

    extracted: list[tuple[MemoryKind, str]] = []
    seen_lower: set[str] = set()

    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        cleaned = sentence.strip().rstrip(".!?")
        if len(cleaned) < 10 or len(cleaned) > 260:
            continue
        if contains_secret_like_content(cleaned):
            continue
        for pattern in _PREFERENCE_PATTERNS:
            match = pattern.search(cleaned)
            if not match:
                continue
            fact = match.group(1).strip().rstrip(".!?")
            if len(fact) < 8:
                continue
            normalized = fact.lower()
            if normalized not in seen_lower:
                seen_lower.add(normalized)
                extracted.append((MemoryKind.SEMANTIC, fact[:240]))
            break

    return extracted[:3]


async def store_extracted_memories(
    session: AsyncSession,
    *,
    user_id: UUID,
    workspace_id: UUID | None,
    source_session_id: UUID | None,
    candidates: list[tuple[MemoryKind, str]],
    embedding_provider: Any | None = None,
) -> list[UserMemory]:
    if not candidates:
        return []

    cleaned_candidates: list[tuple[MemoryKind, str]] = []
    for kind, content in candidates:
        trimmed = " ".join(content.split())
        if not trimmed or contains_secret_like_content(trimmed):
            continue
        cleaned_candidates.append((kind, trimmed[:500]))
    if not cleaned_candidates:
        return []

    candidate_lowers = {content.lower() for _, content in cleaned_candidates}
    ws_clause = (
        UserMemory.workspace_id == workspace_id
        if workspace_id is not None
        else UserMemory.workspace_id.is_(None)
    )
    existing_contents = list(
        await session.scalars(
            select(func.lower(UserMemory.content)).where(
                UserMemory.user_id == user_id,
                ws_clause,
                func.lower(UserMemory.content).in_(candidate_lowers),
            )
        )
    )
    existing_lower = {str(val).strip().lower() for val in existing_contents if val}

    created: list[UserMemory] = []
    for kind, trimmed in cleaned_candidates:
        if trimmed.lower() in existing_lower:
            continue
        vector = await compute_memory_embedding(trimmed, embedding_provider=embedding_provider)
        record = UserMemory(
            user_id=user_id,
            workspace_id=workspace_id,
            kind=kind,
            content=trimmed,
            source_session_id=source_session_id,
            enabled=True,
            embedding=vector,
        )
        session.add(record)
        existing_lower.add(trimmed.lower())
        created.append(record)

    if created:
        await session.commit()
    return created


async def recall_relevant_memories(
    session: AsyncSession,
    *,
    user_id: UUID,
    workspace_id: UUID | None,
    query: str,
    top_k: int = 5,
    embedding_provider: Any | None = None,
) -> list[str]:
    ws_clause = (
        UserMemory.workspace_id == workspace_id
        if workspace_id is not None
        else UserMemory.workspace_id.is_(None)
    )
    query_vec = await compute_memory_embedding(query, embedding_provider=embedding_provider)
    memories_by_id: dict[UUID, UserMemory] = {}
    ordered_memories: list[UserMemory] = []

    # Leverage pgvector cosine-distance ANN index when query embedding is available on a live AsyncSession.
    if query_vec is not None and isinstance(session, AsyncSession):
        try:
            emb_expr = (
                sa_cast(UserMemory.embedding, Vector(1536))
                if len(query_vec) == 1536
                else UserMemory.embedding
            )
            vec_rows = list(
                await session.scalars(
                    select(UserMemory)
                    .where(
                        UserMemory.user_id == user_id,
                        ws_clause,
                        UserMemory.enabled.is_(True),
                        UserMemory.embedding.is_not(None),
                        func.vector_dims(UserMemory.embedding) == len(query_vec),
                    )
                    .order_by(emb_expr.cosine_distance(query_vec).asc())
                    .limit(25)
                )
            )
            for mem in vec_rows:
                memories_by_id[mem.id] = mem
                ordered_memories.append(mem)
        except Exception as exc:  # noqa: BLE001
            # SQLite in unit tests lacks pgvector's vector_dims(); log SQL/driver fallbacks cleanly.
            from sqlalchemy.exc import SQLAlchemyError

            if not isinstance(exc, (SQLAlchemyError, ValueError)):
                raise
            logger.debug("pgvector memory recall fallback to recency scan: %s", exc)

    recent_rows = list(
        await session.scalars(
            select(UserMemory)
            .where(
                UserMemory.user_id == user_id,
                ws_clause,
                UserMemory.enabled.is_(True),
            )
            .order_by(UserMemory.updated_at.desc())
            .limit(50)
        )
    )
    for mem in recent_rows:
        if mem.id not in memories_by_id:
            memories_by_id[mem.id] = mem
            ordered_memories.append(mem)

    if not ordered_memories:
        return []

    query_tokens = set(_TOKEN_RE.findall((query or "").lower()))
    scored: list[tuple[float, int, UserMemory]] = []
    for idx, mem in enumerate(ordered_memories):
        mem_tokens = set(_TOKEN_RE.findall(mem.content.lower()))
        lexical = len(query_tokens.intersection(mem_tokens)) / max(len(query_tokens), 1) if query_tokens else 0.0
        mem_vec = list(mem.embedding) if mem.embedding is not None else None
        semantic_sim = _cosine_similarity(query_vec, mem_vec) if (query_vec and mem_vec) else 0.0
        # Semantic preferences always get a slight base relevance so formatting/stack preferences apply reliably.
        base = 0.25 if mem.kind == MemoryKind.SEMANTIC else 0.0
        recency_bonus = max(0.0, 0.1 - idx * 0.005)
        relevance = (0.65 * semantic_sim + 0.35 * lexical) if (query_vec and mem_vec) else lexical
        score = base + relevance + recency_bonus
        scored.append((score, -idx, mem))

    scored.sort(key=lambda entry: (-entry[0], -entry[1]))
    results: list[str] = []
    for _score, _neg_idx, mem in scored[: max(1, top_k)]:
        label = "Preference/Fact" if mem.kind == MemoryKind.SEMANTIC else "Session Note"
        results.append(f"[{label}] {mem.content}")
    return results


async def _store_candidates_in_process(
    *,
    user_id: UUID,
    workspace_id: UUID | None,
    session_id: UUID | None,
    candidates: list[tuple[MemoryKind, str]],
) -> None:
    from app.db.session import SessionLocal

    if not candidates:
        return
    try:
        async with SessionLocal() as session:
            await store_extracted_memories(
                session,
                user_id=user_id,
                workspace_id=workspace_id,
                source_session_id=session_id,
                candidates=candidates,
            )
    except Exception:  # noqa: BLE001
        logger.warning("In-process memory extraction failed", exc_info=True)


async def dispatch_memory_extraction(
    *,
    user_id: UUID,
    workspace_id: UUID | None,
    session_id: UUID | None,
    user_message: str,
    assistant_answer: str,
    settings: Settings | None = None,
) -> None:
    candidates = extract_candidate_memories(
        user_message=user_message,
        assistant_answer=assistant_answer,
    )
    if not candidates:
        return

    resolved = settings or get_settings()
    mode = resolved.ingestion_worker_mode.lower()
    use_celery = mode == "celery" or (mode == "auto" and bool(resolved.resolved_celery_broker_url))
    if use_celery:
        try:
            from app.worker.tasks import extract_turn_memories_task

            serialized_candidates = [[kind.value, content] for kind, content in candidates]
            await asyncio.to_thread(
                extract_turn_memories_task.delay,
                str(user_id),
                str(workspace_id) if workspace_id is not None else None,
                str(session_id) if session_id is not None else None,
                serialized_candidates,
            )
            return
        except Exception:  # noqa: BLE001
            logger.warning("Celery memory extraction dispatch failed; falling back to in-process", exc_info=True)

    task = asyncio.create_task(
        _store_candidates_in_process(
            user_id=user_id,
            workspace_id=workspace_id,
            session_id=session_id,
            candidates=candidates,
        )
    )
    _BACKGROUND_MEMORY_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_MEMORY_TASKS.discard)


async def shutdown_memory_tasks() -> None:
    tasks = list(_BACKGROUND_MEMORY_TASKS)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
