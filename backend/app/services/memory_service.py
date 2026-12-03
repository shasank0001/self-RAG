from __future__ import annotations

import asyncio
import logging
import re
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.models.memory_and_digest import MemoryKind, UserMemory

logger = logging.getLogger(__name__)
_BACKGROUND_MEMORY_TASKS: set[asyncio.Task[object]] = set()

_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")
_SECRET_PATTERNS = re.compile(
    r"(sk-[a-zA-Z0-9]{16,}|srk_[a-zA-Z0-9_-]{12,}|ntn_[a-zA-Z0-9]{12,}|ya29\.[a-zA-Z0-9._-]+|bearer\s+[a-zA-Z0-9._-]{16,}|password\s*[:=]|api[_-]?key\s*[:=])",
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
) -> list[UserMemory]:
    if not candidates:
        return []

    ws_clause = (
        UserMemory.workspace_id == workspace_id
        if workspace_id is not None
        else UserMemory.workspace_id.is_(None)
    )
    existing = list(
        await session.scalars(
            select(UserMemory).where(UserMemory.user_id == user_id, ws_clause)
        )
    )
    existing_lower = {m.content.strip().lower() for m in existing}

    created: list[UserMemory] = []
    for kind, content in candidates:
        trimmed = content.strip()
        if not trimmed or contains_secret_like_content(trimmed):
            continue
        if trimmed.lower() in existing_lower:
            continue
        record = UserMemory(
            user_id=user_id,
            workspace_id=workspace_id,
            kind=kind,
            content=trimmed[:500],
            source_session_id=source_session_id,
            enabled=True,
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
) -> list[str]:
    ws_clause = (
        UserMemory.workspace_id == workspace_id
        if workspace_id is not None
        else UserMemory.workspace_id.is_(None)
    )
    memories = list(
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
    if not memories:
        return []

    query_tokens = set(_TOKEN_RE.findall((query or "").lower()))
    scored: list[tuple[float, int, UserMemory]] = []
    for idx, mem in enumerate(memories):
        mem_tokens = set(_TOKEN_RE.findall(mem.content.lower()))
        overlap = len(query_tokens.intersection(mem_tokens)) / max(len(query_tokens), 1) if query_tokens else 0.0
        # Semantic preferences always get a slight base relevance so formatting/stack preferences apply reliably.
        base = 0.25 if mem.kind == MemoryKind.SEMANTIC else 0.0
        recency_bonus = max(0.0, 0.1 - idx * 0.005)
        score = base + overlap + recency_bonus
        scored.append((score, -idx, mem))

    scored.sort(key=lambda entry: (-entry[0], -entry[1]))
    results: list[str] = []
    for _score, _neg_idx, mem in scored[: max(1, top_k)]:
        label = "Preference/Fact" if mem.kind == MemoryKind.SEMANTIC else "Session Note"
        results.append(f"[{label}] {mem.content}")
    return results


async def _extract_memories_in_process(
    *,
    user_id: UUID,
    workspace_id: UUID | None,
    session_id: UUID | None,
    user_message: str,
    assistant_answer: str,
) -> None:
    from app.db.session import SessionLocal

    candidates = extract_candidate_memories(
        user_message=user_message,
        assistant_answer=assistant_answer,
    )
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

            extract_turn_memories_task.delay(
                str(user_id),
                str(workspace_id) if workspace_id is not None else None,
                str(session_id) if session_id is not None else None,
                user_message,
                assistant_answer,
            )
            return
        except Exception:  # noqa: BLE001
            logger.warning("Celery memory extraction dispatch failed; falling back to in-process", exc_info=True)

    task = asyncio.create_task(
        _extract_memories_in_process(
            user_id=user_id,
            workspace_id=workspace_id,
            session_id=session_id,
            user_message=user_message,
            assistant_answer=assistant_answer,
        )
    )
    _BACKGROUND_MEMORY_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_MEMORY_TASKS.discard)
