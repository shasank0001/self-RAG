from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.core.http_client import close_http_client
from app.models.connector import Connector, SyncRun, SyncRunStatus, SyncTrigger
from app.models.ingestion_job import IngestionJob, IngestionStatus
from app.services.connectors.base import ConnectorError
from app.services.connectors.sync_engine import find_due_connector_ids, run_connector_sync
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
        await close_http_client()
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
        await close_http_client()
        await engine.dispose()


@celery_app.task(name="app.worker.tasks.process_ingestion_job")
def process_ingestion_job(job_id: str) -> dict[str, object]:
    return asyncio.run(_run_job_async(UUID(job_id)))


@celery_app.task(name="app.worker.tasks.recover_abandoned_ingestion_jobs")
def recover_abandoned_ingestion_jobs() -> dict[str, int]:
    return asyncio.run(_recover_abandoned_async())


async def _run_connector_sync_async(
    connector_id: UUID,
    trigger: SyncTrigger,
    sync_run_id: UUID | None,
) -> dict[str, object]:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        vector_index = (
            PgVectorIndex(session_factory=session_factory)
            if settings.vector_index_backend.lower() == "pgvector"
            else build_vector_index(settings)
        )
        async with session_factory() as session:
            run = await run_connector_sync(
                session,
                connector_id=connector_id,
                trigger=trigger,
                sync_run_id=sync_run_id,
                vector_index=vector_index,
                settings=settings,
            )
            return {
                "connector_id": str(connector_id),
                "sync_run_id": str(run.id),
                "status": run.status.value,
                "items_added": run.items_added,
                "items_updated": run.items_updated,
                "items_deleted": run.items_deleted,
                "items_skipped": run.items_skipped,
            }
    finally:
        await close_http_client()
        await engine.dispose()


async def _schedule_due_connectors_async() -> dict[str, int]:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        dispatched_runs: list[tuple[UUID, UUID]] = []
        async with session_factory() as session:
            due_ids = await find_due_connector_ids(session)
            for connector_id in due_ids:
                connector = await session.scalar(
                    select(Connector).where(Connector.id == connector_id).with_for_update(skip_locked=True)
                )
                if connector is None or connector.last_sync_status in {
                    SyncRunStatus.QUEUED.value,
                    SyncRunStatus.RUNNING.value,
                }:
                    continue
                sync_run = SyncRun(
                    connector_id=connector.id,
                    status=SyncRunStatus.QUEUED,
                    trigger=SyncTrigger.SCHEDULED,
                )
                connector.last_sync_status = SyncRunStatus.QUEUED.value
                session.add(sync_run)
                await session.flush()
                dispatched_runs.append((connector.id, sync_run.id))
            await session.commit()
        for connector_id, run_id in dispatched_runs:
            sync_connector_task.delay(str(connector_id), SyncTrigger.SCHEDULED.value, str(run_id))
        return {"dispatched": len(dispatched_runs)}
    finally:
        await close_http_client()
        await engine.dispose()


@celery_app.task(bind=True, max_retries=4, name="app.worker.tasks.sync_connector_task")
def sync_connector_task(
    self,
    connector_id: str,
    trigger: str = "manual",
    sync_run_id: str | None = None,
) -> dict[str, object]:
    parsed_trigger = SyncTrigger(trigger) if trigger in {"manual", "scheduled"} else SyncTrigger.MANUAL
    parsed_run_id = UUID(sync_run_id) if sync_run_id else None
    try:
        return asyncio.run(_run_connector_sync_async(UUID(connector_id), parsed_trigger, parsed_run_id))
    except ConnectorError as exc:
        if exc.retriable:
            countdown = exc.retry_after_seconds or (15 * (2 ** self.request.retries))
            raise self.retry(exc=exc, countdown=min(countdown, 600))
        raise


@celery_app.task(name="app.worker.tasks.schedule_due_connector_syncs")
def schedule_due_connector_syncs() -> dict[str, int]:
    return asyncio.run(_schedule_due_connectors_async())


async def _extract_turn_memories_async(
    user_id: UUID,
    workspace_id: UUID | None,
    session_id: UUID | None,
    raw_candidates: list[list[str]],
) -> dict[str, int]:
    from app.models.memory_and_digest import MemoryKind
    from app.services.memory_service import store_extracted_memories

    candidates: list[tuple[MemoryKind, str]] = []
    for item in raw_candidates:
        if isinstance(item, list) and len(item) == 2:
            try:
                candidates.append((MemoryKind(item[0]), str(item[1])))
            except ValueError:
                continue
    if not candidates:
        return {"stored": 0}
    settings = get_settings()
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with session_factory() as session:
            created = await store_extracted_memories(
                session,
                user_id=user_id,
                workspace_id=workspace_id,
                source_session_id=session_id,
                candidates=candidates,
            )
            return {"stored": len(created)}
    finally:
        await close_http_client()
        await engine.dispose()


async def _run_digest_async(schedule_id: UUID, trigger: str, run_id: UUID | None) -> dict[str, object]:
    from app.services.digests import run_digest

    settings = get_settings()
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with session_factory() as session:
            run = await run_digest(session, schedule_id=schedule_id, trigger=trigger, run_id=run_id)
            return {
                "schedule_id": str(schedule_id),
                "run_id": str(run.id),
                "status": run.status.value,
                "items_covered": run.items_covered,
            }
    finally:
        await close_http_client()
        await engine.dispose()


async def _schedule_due_digests_async() -> dict[str, int]:
    from app.models.memory_and_digest import DigestRun, DigestRunStatus, DigestSchedule
    from app.services.digests import _cadence_interval, find_due_digest_schedule_ids, is_schedule_in_flight

    settings = get_settings()
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        dispatched: list[tuple[UUID, UUID]] = []
        now = datetime.now(UTC)
        async with session_factory() as session:
            due_ids = await find_due_digest_schedule_ids(session, now=now)
            for sched_id in due_ids:
                sched = await session.scalar(
                    select(DigestSchedule).where(DigestSchedule.id == sched_id).with_for_update(skip_locked=True)
                )
                if sched is None or not sched.enabled or is_schedule_in_flight(sched, now=now):
                    continue
                interval = _cadence_interval(sched.cadence)
                if sched.last_run_at is not None and sched.last_run_at > (now - interval):
                    continue
                run = DigestRun(
                    schedule_id=sched.id,
                    status=DigestRunStatus.QUEUED,
                    trigger="scheduled",
                )
                sched.last_run_status = DigestRunStatus.QUEUED.value
                session.add(run)
                await session.flush()
                dispatched.append((sched.id, run.id))
            await session.commit()
        for sched_id, run_id in dispatched:
            run_digest_task.delay(str(sched_id), "scheduled", str(run_id))
        return {"dispatched": len(dispatched)}
    finally:
        await close_http_client()
        await engine.dispose()


@celery_app.task(name="app.worker.tasks.extract_turn_memories_task")
def extract_turn_memories_task(
    user_id: str,
    workspace_id: str | None,
    session_id: str | None,
    candidates: list[list[str]],
) -> dict[str, int]:
    return asyncio.run(
        _extract_turn_memories_async(
            UUID(user_id),
            UUID(workspace_id) if workspace_id else None,
            UUID(session_id) if session_id else None,
            candidates,
        )
    )


@celery_app.task(name="app.worker.tasks.run_digest_task")
def run_digest_task(schedule_id: str, trigger: str = "manual", run_id: str | None = None) -> dict[str, object]:
    return asyncio.run(
        _run_digest_async(UUID(schedule_id), trigger, UUID(run_id) if run_id else None)
    )


@celery_app.task(name="app.worker.tasks.schedule_due_digests")
def schedule_due_digests() -> dict[str, int]:
    return asyncio.run(_schedule_due_digests_async())
