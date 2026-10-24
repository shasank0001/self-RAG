from __future__ import annotations

import asyncio
import logging

from app.core.config import get_settings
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


async def recover_ingestion_worker() -> None:
    await schedule_ingestion_worker()


async def schedule_ingestion_worker() -> None:
    global _worker_task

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
