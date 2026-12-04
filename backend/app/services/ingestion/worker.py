from __future__ import annotations

import asyncio
import logging
from uuid import UUID

from app.core.config import Settings, get_settings
from app.db.session import SessionLocal
from app.services.ingestion.service import (
    claim_next_queued_job,
    handle_job_failure,
    process_running_job,
    recover_abandoned_jobs,
)

logger = logging.getLogger(__name__)
_worker_lock = asyncio.Lock()
_worker_task: asyncio.Task[None] | None = None
_celery_fallback_requested = False


def use_celery_worker(settings: Settings | None = None) -> bool:
    resolved = settings or get_settings()
    mode = resolved.ingestion_worker_mode.strip().lower()
    if mode == "celery":
        return True
    if mode in {"inprocess", "disabled"}:
        return False
    return bool(resolved.resolved_celery_broker_url)


def inprocess_worker_enabled(settings: Settings | None = None) -> bool:
    resolved = settings or get_settings()
    mode = resolved.ingestion_worker_mode.strip().lower()
    if mode == "disabled":
        return False
    return not use_celery_worker(resolved)


async def dispatch_ingestion_job(job_id: UUID, settings: Settings | None = None) -> bool:
    """Dispatch an ingestion job to Celery when configured; returns False if caller should use in-process worker."""
    global _celery_fallback_requested
    resolved = settings or get_settings()
    if not use_celery_worker(resolved):
        return False

    from app.worker.tasks import process_ingestion_job

    try:
        await asyncio.to_thread(process_ingestion_job.delay, str(job_id))
        return True
    except Exception:
        logger.exception("Failed to dispatch ingestion job to Celery", extra={"job_id": str(job_id)})
        if resolved.ingestion_worker_mode.strip().lower() == "celery":
            raise
        _celery_fallback_requested = True
        return False


async def recover_ingestion_worker() -> None:
    if not inprocess_worker_enabled():
        return
    await schedule_ingestion_worker()


async def schedule_ingestion_worker(*, force: bool = False) -> None:
    global _worker_task, _celery_fallback_requested

    effective_force = force or _celery_fallback_requested
    _celery_fallback_requested = False
    if effective_force:
        if get_settings().ingestion_worker_mode.strip().lower() == "disabled":
            return
    elif not inprocess_worker_enabled():
        return

    async with _worker_lock:
        if _worker_task is None or _worker_task.done():
            _worker_task = asyncio.create_task(_drain_queue_once(), name="ingestion-worker")


async def shutdown_ingestion_worker() -> None:
    global _worker_task

    async with _worker_lock:
        if _worker_task is None or _worker_task.done():
            _worker_task = None
            return

        _worker_task.cancel()
        try:
            await _worker_task
        except asyncio.CancelledError:
            pass
        finally:
            _worker_task = None


async def _drain_queue_once() -> None:
    settings = get_settings()

    while True:
        try:
            async with SessionLocal() as claim_session:
                await recover_abandoned_jobs(claim_session, settings=settings)
                job_id = await claim_next_queued_job(claim_session)
        except Exception:
            logger.exception("Unable to claim ingestion work; retrying")
            await asyncio.sleep(1)
            continue

        if job_id is None:
            await asyncio.sleep(1)
            continue

        try:
            async with SessionLocal() as process_session:
                await process_running_job(process_session, job_id=job_id, settings=settings)
        except Exception as exc:  # noqa: BLE001
            logger.exception("ingestion worker failed while processing a job", extra={"job_id": str(job_id)})
            try:
                async with SessionLocal() as failure_session:
                    await handle_job_failure(
                        failure_session,
                        job_id=job_id,
                        error=exc,
                        settings=settings,
                    )
            except Exception:
                logger.exception("Unable to record ingestion failure; recovery will reclaim the job")
                await asyncio.sleep(1)
