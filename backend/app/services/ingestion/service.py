from __future__ import annotations

import asyncio
import inspect
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.config import Settings, get_settings
from app.core.errors import BadRequestError, NotFoundError
from app.services.authorization import bin_access_clause
from app.models.bin import Bin
from app.models.ingestion_job import IngestionJob, IngestionStatus
from app.models.item import Item, ItemSourceType
from app.models.item_version import ItemVersion
from app.models.user import User
from app.services.ingestion.chunking import build_chunks
from app.services.ingestion.contextual import generate_chunk_contexts
from app.services.ingestion.embeddings import EmbeddingProvider, build_embedding_provider_from_values, validate_embedding_dimensions
from app.services.ingestion.errors import IngestionError, ParserExecutionError
from app.services.ingestion.metrics import get_ingestion_metrics_registry
from app.services.ingestion.parsers import ParsePayload, ParserFactory
from app.services.ingestion.vector_index import VectorIndex, VectorPayload, build_vector_index
from app.services.storage import build_object_store

logger = logging.getLogger(__name__)
metrics = get_ingestion_metrics_registry()

_ALLOWED_TRANSITIONS: dict[IngestionStatus, set[IngestionStatus]] = {
    IngestionStatus.QUEUED: {IngestionStatus.RUNNING},
    IngestionStatus.RUNNING: {IngestionStatus.QUEUED, IngestionStatus.SUCCEEDED, IngestionStatus.FAILED},
    IngestionStatus.SUCCEEDED: set(),
    IngestionStatus.FAILED: set(),
}


@dataclass(slots=True)
class QueuedIngestionResult:
    item: Item
    job: IngestionJob


@dataclass(slots=True)
class FailureAction:
    requeued: bool
    retry_delay_seconds: int | None


def _apply_transition(
    job: IngestionJob,
    *,
    to_status: IngestionStatus,
    now: datetime,
    last_error: str | None = None,
    next_attempt_at: datetime | None = None,
) -> None:
    if to_status != job.status and to_status not in _ALLOWED_TRANSITIONS[job.status]:
        raise ValueError(f"Invalid transition from {job.status.value} to {to_status.value}")

    job.status = to_status
    job.last_error = last_error

    if to_status == IngestionStatus.RUNNING:
        job.started_at = now
        job.completed_at = None

    if to_status == IngestionStatus.QUEUED:
        job.next_attempt_at = next_attempt_at or now
        job.completed_at = None

    if to_status in {IngestionStatus.SUCCEEDED, IngestionStatus.FAILED}:
        job.completed_at = now


def _create_job(
    *,
    user_id: UUID,
    bin_id: UUID,
    item_id: UUID,
    source_name: str,
    max_attempts: int,
) -> IngestionJob:
    now = datetime.now(UTC)
    return IngestionJob(
        user_id=user_id,
        bin_id=bin_id,
        item_id=item_id,
        source_name=source_name,
        status=IngestionStatus.QUEUED,
        attempt_count=0,
        max_attempts=max_attempts,
        queued_at=now,
        next_attempt_at=now,
    )


async def queue_text_ingestion(
    session: AsyncSession,
    *,
    user: User,
    bin_record: Bin,
    text: str,
    source_name: str | None,
    settings: Settings | None = None,
) -> QueuedIngestionResult:
    settings = settings or get_settings()
    if not text.strip():
        raise BadRequestError(code="invalid_text", message="Text payload must not be empty")

    normalized_name = source_name.strip() if source_name else f"text-{uuid4().hex}.txt"
    item = Item(
        user_id=user.id,
        bin_id=bin_record.id,
        source_type=ItemSourceType.TEXT,
        source_name=normalized_name,
        media_type="text/plain",
        raw_text=text,
    )
    session.add(item)
    await session.flush()

    session.add(
        ItemVersion(
            item_id=item.id,
            version_number=item.current_version or 1,
            uploaded_by=user.id,
            source_name=item.source_name,
            media_type=item.media_type,
            raw_text=text,
            status="queued",
        )
    )

    job = _create_job(
        user_id=user.id,
        bin_id=bin_record.id,
        item_id=item.id,
        source_name=item.source_name,
        max_attempts=settings.ingestion_max_attempts,
    )
    session.add(job)

    await session.commit()
    await session.refresh(item)
    await session.refresh(job)
    metrics.incr("queued")
    return QueuedIngestionResult(item=item, job=job)


async def queue_upload_ingestion(
    session: AsyncSession,
    *,
    user: User,
    bin_record: Bin,
    source_name: str,
    media_type: str,
    storage_path: str,
    settings: Settings | None = None,
) -> QueuedIngestionResult:
    settings = settings or get_settings()

    item = Item(
        user_id=user.id,
        bin_id=bin_record.id,
        source_type=ItemSourceType.UPLOAD,
        source_name=source_name,
        media_type=media_type,
        storage_path=storage_path,
    )
    session.add(item)
    await session.flush()

    session.add(
        ItemVersion(
            item_id=item.id,
            version_number=item.current_version or 1,
            uploaded_by=user.id,
            source_name=item.source_name,
            media_type=item.media_type,
            storage_path=storage_path,
            status="queued",
        )
    )

    job = _create_job(
        user_id=user.id,
        bin_id=bin_record.id,
        item_id=item.id,
        source_name=item.source_name,
        max_attempts=settings.ingestion_max_attempts,
    )
    session.add(job)

    await session.commit()
    await session.refresh(item)
    await session.refresh(job)
    metrics.incr("queued")
    return QueuedIngestionResult(item=item, job=job)


async def _sync_item_version_status(
    session: AsyncSession,
    *,
    item_id: UUID | None,
    version_number: int,
    status: str,
    content_hash: str | None = None,
    chunk_count: int | None = None,
) -> None:
    if item_id is None or not isinstance(session, AsyncSession):
        return
    if status == "ready":
        await session.execute(
            update(ItemVersion)
            .where(
                ItemVersion.item_id == item_id,
                ItemVersion.version_number != version_number,
                ItemVersion.status == "ready",
            )
            .values(status="superseded")
        )
    values: dict[str, object] = {"status": status}
    if content_hash is not None:
        values["content_hash"] = content_hash
    if chunk_count is not None:
        values["chunk_count"] = chunk_count
    await session.execute(
        update(ItemVersion)
        .where(ItemVersion.item_id == item_id, ItemVersion.version_number == version_number)
        .values(**values)
    )


def persist_uploaded_file(*, source_name: str, content: bytes, settings: Settings | None = None) -> str:
    store = build_object_store(settings)
    return store.put(source_name=source_name, content=content)


async def persist_uploaded_file_async(*, source_name: str, content: bytes, settings: Settings | None = None) -> str:
    store = build_object_store(settings)
    return await store.put_async(source_name=source_name, content=content)


async def claim_next_queued_job(session: AsyncSession) -> UUID | None:
    now = datetime.now(UTC)
    result = await session.execute(
        select(IngestionJob)
        .where(
            IngestionJob.status == IngestionStatus.QUEUED,
            IngestionJob.next_attempt_at <= now,
        )
        .order_by(IngestionJob.queued_at.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    job = result.scalar_one_or_none()
    if job is None:
        return None

    _apply_transition(job, to_status=IngestionStatus.RUNNING, now=now)
    job.attempt_count += 1
    await session.commit()
    metrics.incr("running")
    return job.id


async def recover_abandoned_jobs(session: AsyncSession, *, settings: Settings | None = None) -> int:
    settings = settings or get_settings()
    now = datetime.now(UTC)
    cutoff = now - timedelta(seconds=settings.ingestion_recovery_timeout_seconds)
    result = await session.execute(
        select(IngestionJob)
        .where(IngestionJob.status == IngestionStatus.RUNNING,
               (IngestionJob.started_at <= cutoff) | IngestionJob.started_at.is_(None))
        .with_for_update(skip_locked=True, of=IngestionJob)
    )
    jobs = list(result.scalars().all())
    for job in jobs:
        exhausted = job.attempt_count >= job.max_attempts
        _apply_transition(job, to_status=IngestionStatus.FAILED if exhausted else IngestionStatus.QUEUED,
                          now=now, last_error="Ingestion was interrupted", next_attempt_at=now)
    if jobs:
        await session.commit()
    return len(jobs)


def _log_stage(job: IngestionJob, stage: str, duration_ms: float) -> None:
    logger.info(
        "ingestion stage completed",
        extra={
            "job_id": str(job.id),
            "item_id": str(job.item_id) if job.item_id else None,
            "bin_id": str(job.bin_id),
            "stage": stage,
            "duration_ms": round(duration_ms, 2),
        },
    )
    metrics.observe_stage(stage, duration_ms)


def _resolve_item_storage_path(item: Item) -> str | None:
    if item.source_type == ItemSourceType.TEXT:
        return None
    if (
        item.source_type
        in {
            ItemSourceType.WEB,
            ItemSourceType.NOTION,
            ItemSourceType.GDRIVE,
            ItemSourceType.GITHUB,
            ItemSourceType.LOCAL_FOLDER,
        }
        and not item.storage_path
        and item.raw_text is not None
    ):
        return None
    if not item.storage_path:
        raise ParserExecutionError(message="Upload item is missing storage_path")
    return item.storage_path


def _load_file_bytes(item: Item, settings: Settings | None = None) -> bytes | None:
    storage_path = _resolve_item_storage_path(item)
    if storage_path is None:
        return None

    store = build_object_store(settings)
    try:
        return store.get(storage_path)
    except FileNotFoundError as exc:
        raise ParserExecutionError(message="Uploaded source file is missing from storage") from exc


async def _load_file_bytes_async(item: Item, settings: Settings | None = None) -> bytes | None:
    storage_path = _resolve_item_storage_path(item)
    if storage_path is None:
        return None

    store = build_object_store(settings)
    try:
        return await store.get_async(storage_path)
    except FileNotFoundError as exc:
        raise ParserExecutionError(message="Uploaded source file is missing from storage") from exc


async def process_running_job(
    session: AsyncSession,
    *,
    job_id: UUID,
    settings: Settings | None = None,
    embedding_provider: EmbeddingProvider | None = None,
    vector_index: VectorIndex | None = None,
) -> None:
    settings = settings or get_settings()
    vector_index = vector_index or build_vector_index(settings)

    # Take a shared lock on the bin so concurrent uploads to the same bin can run
    # in parallel while bin deletion (exclusive FOR UPDATE) still waits for in-flight work.
    await session.execute(
        select(Bin.id)
        .where(Bin.id == select(IngestionJob.bin_id).where(IngestionJob.id == job_id).scalar_subquery())
        .with_for_update(read=True)
    )
    result = await session.execute(
        select(IngestionJob)
        .where(IngestionJob.id == job_id)
        .options(joinedload(IngestionJob.item), joinedload(IngestionJob.bin))
        .with_for_update(of=IngestionJob)
    )
    job = result.scalar_one_or_none()
    if job is None:
        raise NotFoundError(message="Ingestion job not found")
    if job.status != IngestionStatus.RUNNING:
        raise IngestionError(
            code="invalid_job_status",
            message="Only running jobs can be processed",
            stage="orchestrator",
            retriable=False,
        )
    if job.item is None:
        raise IngestionError(code="missing_item", message="Ingestion job is missing linked item", stage="orchestrator")
    if job.bin is None:
        raise IngestionError(code="missing_bin", message="Ingestion job is missing linked bin", stage="orchestrator")

    emb_provider = job.bin.embedding_provider
    emb_model = job.bin.embedding_model
    emb_dimensions = job.bin.embedding_dimensions
    if not emb_provider or not emb_model or not emb_dimensions:
        raise IngestionError(code="bin_embedding_unconfigured", message="Bin embedding configuration is missing", stage="embed", retriable=False)
    effective_settings = settings
    if isinstance(session, AsyncSession):
        try:
            from app.services.ai_settings import resolve_effective_ai_config

            effective_settings, _effective_config, _ = await resolve_effective_ai_config(
                session,
                user_id=job.user_id,
                workspace_id=getattr(job.bin, "workspace_id", None),
                base_settings=settings,
            )
        except Exception:  # noqa: BLE001
            logger.debug("Using base settings for ingestion job %s", job.id)

    if embedding_provider is None:
        embedding_provider = build_embedding_provider_from_values(
            provider_name=emb_provider,
            model_name=emb_model,
            dimensions=emb_dimensions,
            settings=effective_settings,
        )

    parse_start = time.perf_counter()
    file_bytes = await _load_file_bytes_async(job.item, settings=settings)
    payload = ParsePayload(
        source_name=job.item.source_name,
        source_type=job.item.source_type,
        media_type=job.item.media_type,
        raw_text=job.item.raw_text,
        file_bytes=file_bytes,
    )
    create_parser_params = inspect.signature(ParserFactory.create_parser).parameters
    if "settings" in create_parser_params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in create_parser_params.values()
    ):
        parser = ParserFactory.create_parser(payload, settings=settings)
    else:
        parser = ParserFactory.create_parser(payload)
    parsed = await asyncio.to_thread(parser.parse, payload)
    _log_stage(job, "parse", (time.perf_counter() - parse_start) * 1000)

    contextual_enabled = bool(getattr(job.bin, "contextual_retrieval_enabled", False)) or settings.contextual_retrieval_enabled
    raw_content_hash = sha256(parsed.normalized_text.encode("utf-8")).hexdigest()
    content_hash = (
        sha256(f"{raw_content_hash}:ctx=1".encode("utf-8")).hexdigest()
        if contextual_enabled
        else raw_content_hash
    )
    job.content_hash = content_hash

    if job.item.content_hash == content_hash and job.item.chunk_count > 0 and job.item.last_ingested_at is not None:
        _apply_transition(job, to_status=IngestionStatus.SUCCEEDED, now=datetime.now(UTC))
        job.last_error = None
        await _sync_item_version_status(
            session,
            item_id=job.item.id,
            version_number=getattr(job.item, "current_version", 1) or 1,
            status="ready",
            content_hash=content_hash,
            chunk_count=job.item.chunk_count,
        )
        await session.commit()
        metrics.incr("succeeded")
        _log_stage(job, "idempotency_skip", 0.0)
        return

    chunk_start = time.perf_counter()
    current_version = getattr(job.item, "current_version", 1) or 1
    extra_metadata: dict[str, str | int] = {}
    connector_id = getattr(job.item, "connector_id", None)
    if connector_id is not None:
        extra_metadata["connector_id"] = str(connector_id)
    external_url = getattr(job.item, "external_url", None)
    if external_url:
        extra_metadata["external_url"] = str(external_url)

    chunk_records = build_chunks(
        text=parsed.normalized_text,
        item_id=job.item.id,
        bin_id=job.item.bin_id,
        source_name=job.item.source_name,
        source_type=job.item.source_type,
        content_hash=content_hash,
        settings=settings,
        version_number=current_version,
        parser_metadata=parsed.metadata,
        extra_metadata=extra_metadata or None,
    )
    if not chunk_records:
        raise IngestionError(
            code="no_chunks_generated",
            message="Chunker produced zero chunks",
            stage="chunk",
            retriable=False,
        )
    _log_stage(job, "chunk", (time.perf_counter() - chunk_start) * 1000)

    if contextual_enabled:
        ctx_start = time.perf_counter()
        chunk_records = await generate_chunk_contexts(
            document_text=parsed.normalized_text,
            source_name=job.item.source_name,
            chunks=chunk_records,
            settings=effective_settings,
        )
        _log_stage(job, "contextualize", (time.perf_counter() - ctx_start) * 1000)

    embed_start = time.perf_counter()
    vector_payloads: list[VectorPayload] = []
    batch_size = max(1, settings.ingestion_batch_size)
    for offset in range(0, len(chunk_records), batch_size):
        batch = chunk_records[offset : offset + batch_size]
        embeddings = await embedding_provider.embed([chunk.embedding_text or chunk.text for chunk in batch])
        if len(embeddings) != len(batch):
            raise IngestionError(
                code="embedding_count_mismatch",
                message="Embedding provider returned mismatched vector count",
                stage="embed",
                retriable=True,
            )

        validate_embedding_dimensions(vectors=embeddings, expected_dimensions=emb_dimensions, stage="embed")
        for chunk, embedding in zip(batch, embeddings, strict=True):
            vector_payloads.append(
                VectorPayload(
                    id=chunk.chunk_id,
                    values=embedding,
                    metadata=chunk.metadata,
                    parent_chunk_id=chunk.parent_chunk_id,
                    parent_text=chunk.parent_text,
                    context_prefix=chunk.context_prefix,
                )
            )
    _log_stage(job, "embed", (time.perf_counter() - embed_start) * 1000)

    # Delete previous vectors ONLY after new embeddings succeed so rate limits or
    # transient embedding errors never wipe searchable content.
    if job.item.chunk_count > 0 or current_version > 1:
        delete_start = time.perf_counter()
        await vector_index.delete_by_item_id(namespace=job.bin.vector_namespace, item_id=job.item.id)
        _log_stage(job, "delete_old_vectors", (time.perf_counter() - delete_start) * 1000)

    upsert_start = time.perf_counter()
    for offset in range(0, len(vector_payloads), batch_size):
        await vector_index.upsert(
            namespace=job.bin.vector_namespace,
            vectors=vector_payloads[offset : offset + batch_size],
        )
    _log_stage(job, "upsert", (time.perf_counter() - upsert_start) * 1000)

    now = datetime.now(UTC)
    job.item.content_hash = content_hash
    job.item.chunk_count = len(chunk_records)
    job.item.embedding_provider = job.bin.embedding_provider
    job.item.embedding_dimensions = job.bin.embedding_dimensions
    job.item.embedding_model = embedding_provider.model_name
    job.item.last_ingested_at = now
    _apply_transition(job, to_status=IngestionStatus.SUCCEEDED, now=now, last_error=None)
    await _sync_item_version_status(
        session,
        item_id=job.item.id,
        version_number=current_version,
        status="ready",
        content_hash=content_hash,
        chunk_count=len(chunk_records),
    )

    await session.commit()
    metrics.incr("succeeded")


async def handle_job_failure(
    session: AsyncSession,
    *,
    job_id: UUID,
    error: Exception,
    settings: Settings | None = None,
) -> FailureAction:
    settings = settings or get_settings()

    result = await session.execute(select(IngestionJob).where(IngestionJob.id == job_id))
    job = result.scalar_one_or_none()
    if job is None:
        return FailureAction(requeued=False, retry_delay_seconds=None)

    now = datetime.now(UTC)
    message = str(error)[:2000]
    job.last_error = message

    retriable = True
    if isinstance(error, IngestionError):
        retriable = error.retriable

    if retriable and job.attempt_count < job.max_attempts:
        retry_delay = settings.ingestion_retry_backoff_seconds * (2 ** max(job.attempt_count - 1, 0))
        next_attempt = now + timedelta(seconds=retry_delay)
        _apply_transition(
            job,
            to_status=IngestionStatus.QUEUED,
            now=now,
            last_error=message,
            next_attempt_at=next_attempt,
        )
        await session.commit()
        metrics.incr("retries")
        logger.warning(
            "ingestion job scheduled for retry",
            extra={
                "job_id": str(job.id),
                "item_id": str(job.item_id) if job.item_id else None,
                "bin_id": str(job.bin_id),
                "retry_delay_seconds": retry_delay,
                "attempt_count": job.attempt_count,
            },
        )
        return FailureAction(requeued=True, retry_delay_seconds=retry_delay)

    _apply_transition(job, to_status=IngestionStatus.FAILED, now=now, last_error=message)
    if isinstance(session, AsyncSession) and job.item_id is not None:
        item_row = await session.get(Item, job.item_id)
        if item_row is not None:
            await _sync_item_version_status(
                session,
                item_id=item_row.id,
                version_number=item_row.current_version or 1,
                status="failed",
            )
    await session.commit()
    metrics.incr("failed")
    metrics.add_failure(
        {
            "job_id": str(job.id),
            "item_id": str(job.item_id) if job.item_id else None,
            "bin_id": str(job.bin_id),
            "last_error": message,
            "attempt_count": job.attempt_count,
            "max_attempts": job.max_attempts,
            "failed_at": now.isoformat(),
        }
    )

    logger.error(
        "ingestion job failed terminally",
        extra={
            "job_id": str(job.id),
            "item_id": str(job.item_id) if job.item_id else None,
            "bin_id": str(job.bin_id),
            "attempt_count": job.attempt_count,
            "max_attempts": job.max_attempts,
        },
    )
    return FailureAction(requeued=False, retry_delay_seconds=None)


async def get_latest_job_for_item(
    session: AsyncSession,
    *,
    user_id: UUID,
    bin_id: UUID,
    item_id: UUID,
) -> IngestionJob:
    result = await session.execute(
        select(IngestionJob)
        .join(Item, IngestionJob.item_id == Item.id)
        .join(Bin, Bin.id == IngestionJob.bin_id)
        .where(
            IngestionJob.item_id == item_id,
            IngestionJob.bin_id == bin_id,
            bin_access_clause(user_id),
            Item.bin_id == bin_id,
            Item.deleted_at.is_(None),
        )
        .order_by(IngestionJob.created_at.desc())
        .limit(1)
    )
    job = result.scalar_one_or_none()
    if job is None:
        raise NotFoundError(message="Ingestion status not found for item")
    return job


async def get_job_for_user(session: AsyncSession, *, user_id: UUID, job_id: UUID) -> IngestionJob:
    result = await session.execute(select(IngestionJob).join(Bin, Bin.id == IngestionJob.bin_id).where(IngestionJob.id == job_id, bin_access_clause(user_id)))
    job = result.scalar_one_or_none()
    if job is None:
        raise NotFoundError(message="Ingestion job not found")
    return job


async def list_recent_failures(
    session: AsyncSession,
    *,
    user_id: UUID,
    limit: int,
    bin_id: UUID | None = None,
    workspace_id: UUID | None = None,
) -> list[IngestionJob]:
    conditions = [
        bin_access_clause(user_id),
        Bin.workspace_id == workspace_id,
        IngestionJob.status == IngestionStatus.FAILED,
    ]
    if bin_id is not None:
        conditions.append(IngestionJob.bin_id == bin_id)

    result = await session.execute(
        select(IngestionJob).join(Bin, Bin.id == IngestionJob.bin_id)
        .where(*conditions)
        .order_by(IngestionJob.updated_at.desc())
        .limit(limit)
    )
    return list(result.scalars().all())
