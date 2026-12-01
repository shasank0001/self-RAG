from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.models.ingestion_job import IngestionJob, IngestionStatus
from app.services.ingestion.service import (
    _apply_transition,
    handle_job_failure,
    process_running_job,
    recover_abandoned_jobs,
)
from app.services.ingestion.vector_index import PgVectorIndex, build_vector_index
from app.worker.celery_app import celery_app

logger = logging.getLogger(__name__)


async def _run_job_async(job_id: UUID) -> dict[str, object]:
    settings = get_settings()
    # NullPool avoids cross-event-loop / post-fork connection sharing in Celery workers.
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with session_factory() as claim_session:
            result = await claim_session.execute(
                select(IngestionJob).where(IngestionJob.id == job_id).with_for_update(skip_locked=True)
            )
            job = result.scalar_one_or_none()
            if job is None:
                return {"job_id": str(job_id), "status": "skipped", "reason": "not_found_or_locked"}
            if job.status != IngestionStatus.QUEUED:
                return {"job_id": str(job_id), "status": "skipped", "reason": f"status_{job.status.value}"}

            now = datetime.now(UTC)
            _apply_transition(job, to_status=IngestionStatus.RUNNING, now=now)
            job.attempt_count += 1
            await claim_session.commit()

        vector_index = (
            PgVectorIndex(session_factory=session_factory)
            if settings.vector_index_backend.lower() == "pgvector"
            else build_vector_index(settings)
        )
        try:
            async with session_factory() as process_session:
                await process_running_job(
                    process_session,
                    job_id=job_id,
                    settings=settings,
                    vector_index=vector_index,
                )
            return {"job_id": str(job_id), "status": "succeeded"}
        except Exception as exc:  # noqa: BLE001
            logger.exception("celery ingestion task failed", extra={"job_id": str(job_id)})
            async with session_factory() as failure_session:
                action = await handle_job_failure(
                    failure_session,
                    job_id=job_id,
                    error=exc,
                    settings=settings,
                )
            if action.requeued and action.retry_delay_seconds is not None:
                process_ingestion_job.apply_async(
                    args=[str(job_id)],
                    countdown=max(1, action.retry_delay_seconds),
                )
                return {"job_id": str(job_id), "status": "requeued", "retry_delay_seconds": action.retry_delay_seconds}
            return {"job_id": str(job_id), "status": "failed"}
    finally:
        await engine.dispose()


async def _recover_abandoned_async() -> dict[str, int]:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with session_factory() as session:
            recovered = await recover_abandoned_jobs(session, settings=settings)
            queued_ids = list(
                await session.scalars(
                    select(IngestionJob.id)
                    .where(
                        IngestionJob.status == IngestionStatus.QUEUED,
                        IngestionJob.next_attempt_at <= datetime.now(UTC),
                    )
                    .order_by(IngestionJob.queued_at.asc())
                    .limit(50)
                )
            )
        for job_id in queued_ids:
            process_ingestion_job.delay(str(job_id))
        return {"recovered": recovered, "dispatched": len(queued_ids)}
    finally:
        await engine.dispose()


@celery_app.task(name="app.worker.tasks.process_ingestion_job")
def process_ingestion_job(job_id: str) -> dict[str, object]:
    return asyncio.run(_run_job_async(UUID(job_id)))


@celery_app.task(name="app.worker.tasks.recover_abandoned_ingestion_jobs")
def recover_abandoned_ingestion_jobs() -> dict[str, int]:
    return asyncio.run(_recover_abandoned_async())
