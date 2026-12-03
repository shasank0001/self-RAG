from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import Settings, get_settings
from app.models.bin import Bin
from app.models.item import Item
from app.models.memory_and_digest import (
    DigestCadence,
    DigestRun,
    DigestRunStatus,
    DigestSchedule,
)
from app.services.authorization import bin_access_clause

logger = logging.getLogger(__name__)
_BACKGROUND_DIGEST_TASKS: set[asyncio.Task[object]] = set()


_STALE_RUN_TIMEOUT = timedelta(minutes=30)


def _cadence_interval(cadence: DigestCadence) -> timedelta:
    return timedelta(days=7) if cadence == DigestCadence.WEEKLY else timedelta(hours=24)


def is_schedule_in_flight(schedule: DigestSchedule, *, now: datetime | None = None) -> bool:
    if schedule.last_run_status not in {DigestRunStatus.QUEUED.value, DigestRunStatus.RUNNING.value}:
        return False
    reference = now or datetime.now(UTC)
    updated = getattr(schedule, "updated_at", None)
    if updated is not None and updated <= (reference - _STALE_RUN_TIMEOUT):
        return False
    return True


async def find_due_digest_schedule_ids(
    session: AsyncSession,
    *,
    now: datetime | None = None,
) -> list[UUID]:
    reference = now or datetime.now(UTC)
    schedules = list(
        await session.scalars(
            select(DigestSchedule).where(DigestSchedule.enabled.is_(True))
        )
    )
    due: list[UUID] = []
    for schedule in schedules:
        if is_schedule_in_flight(schedule, now=reference):
            continue
        interval = _cadence_interval(schedule.cadence)
        if schedule.last_run_at is None or schedule.last_run_at <= (reference - interval):
            due.append(schedule.id)
    return due


def build_digest_markdown(
    *,
    schedule_name: str,
    cadence: DigestCadence,
    window_start: datetime,
    window_end: datetime,
    items: list[tuple[Item, str]],
) -> tuple[str, list[dict[str, Any]]]:
    lines: list[str] = [
        f"# {schedule_name}",
        "",
        f"- **Cadence:** {cadence.value.capitalize()}",
        f"- **Window:** {window_start.strftime('%Y-%m-%d %H:%M UTC')} → {window_end.strftime('%Y-%m-%d %H:%M UTC')}",
        f"- **Documents changed:** {len(items)}",
        "",
    ]

    citations: list[dict[str, Any]] = []
    if not items:
        lines.append("No new or updated documents were recorded during this window.")
        return "\n".join(lines), citations

    lines.append("## New & Updated Documents")
    lines.append("")
    for item, bin_title in items:
        version = getattr(item, "current_version", 1) or 1
        updated_str = (item.updated_at or window_end).strftime("%Y-%m-%d %H:%M UTC")
        change_note = getattr(item, "change_note", None)
        excerpt = ""
        if item.raw_text:
            snippet = " ".join(item.raw_text.strip().split())
            excerpt = f" — {snippet[:180]}…" if len(snippet) > 180 else f" — {snippet}"
        note_suffix = f" ({change_note})" if change_note else ""
        lines.append(
            f"- **{item.source_name}** (`v{version}`, *{bin_title}*, updated {updated_str}){note_suffix}{excerpt}"
        )
        citations.append(
            {
                "item_id": str(item.id),
                "bin_id": str(item.bin_id),
                "bin_title": bin_title,
                "item_name": item.source_name,
                "version": version,
                "source_type": item.source_type.value if hasattr(item.source_type, "value") else str(item.source_type),
                "updated_at": (item.updated_at or window_end).isoformat(),
            }
        )

    return "\n".join(lines), citations


async def run_digest(
    session: AsyncSession,
    *,
    schedule_id: UUID,
    trigger: str = "manual",
    run_id: UUID | None = None,
    now: datetime | None = None,
) -> DigestRun:
    reference = now or datetime.now(UTC)
    stmt = select(DigestSchedule).where(DigestSchedule.id == schedule_id).options(selectinload(DigestSchedule.bin))
    if isinstance(session, AsyncSession):
        stmt = stmt.with_for_update(of=DigestSchedule, skip_locked=True)
    schedule = await session.scalar(stmt)
    if schedule is None:
        raise RuntimeError(f"Digest schedule {schedule_id} not found or already running.")

    digest_run: DigestRun | None = None
    if run_id is not None:
        digest_run = await session.scalar(select(DigestRun).where(DigestRun.id == run_id))
    if digest_run is None:
        digest_run = DigestRun(
            schedule_id=schedule.id,
            status=DigestRunStatus.RUNNING,
            trigger=trigger,
            started_at=reference,
        )
        session.add(digest_run)
        await session.flush()
    else:
        digest_run.status = DigestRunStatus.RUNNING
        digest_run.started_at = reference

    schedule.last_run_status = DigestRunStatus.RUNNING.value
    await session.flush()
    persisted_run_id = digest_run.id
    run_was_precreated = run_id is not None

    try:
        window_end = reference
        is_first_run = schedule.last_run_at is None
        window_start = schedule.last_run_at or (reference - _cadence_interval(schedule.cadence))

        ws_clause = (
            Bin.workspace_id == schedule.workspace_id
            if schedule.workspace_id is not None
            else Bin.workspace_id.is_(None)
        )
        bin_stmt = select(Bin).where(ws_clause, bin_access_clause(schedule.created_by))
        if schedule.bin_id is not None:
            bin_stmt = bin_stmt.where(Bin.id == schedule.bin_id)
        bins = list(await session.scalars(bin_stmt))
        bin_titles = {b.id: b.title for b in bins}

        items_with_bins: list[tuple[Item, str]] = []
        if bin_titles:
            lower_bound = Item.updated_at >= window_start if is_first_run else Item.updated_at > window_start
            items = list(
                await session.scalars(
                    select(Item)
                    .where(
                        Item.bin_id.in_(list(bin_titles.keys())),
                        Item.deleted_at.is_(None),
                        lower_bound,
                        Item.updated_at <= window_end,
                    )
                    .order_by(Item.updated_at.desc())
                    .limit(50)
                )
            )
            items_with_bins = [(item, bin_titles.get(item.bin_id, "Knowledge Bin")) for item in items]

        markdown, citations = build_digest_markdown(
            schedule_name=schedule.name,
            cadence=schedule.cadence,
            window_start=window_start,
            window_end=window_end,
            items=items_with_bins,
        )

        completed_at = datetime.now(UTC)
        digest_run.status = DigestRunStatus.SUCCEEDED
        digest_run.window_start = window_start
        digest_run.window_end = window_end
        digest_run.items_covered = len(items_with_bins)
        digest_run.summary_markdown = markdown
        digest_run.citations_json = citations
        digest_run.error_message = None
        digest_run.completed_at = completed_at

        schedule.last_run_at = window_end
        schedule.last_run_status = DigestRunStatus.SUCCEEDED.value
        await session.commit()
        return digest_run
    except Exception:  # noqa: BLE001
        logger.exception("Digest run failed for schedule %s", schedule_id)
        failed_at = datetime.now(UTC)
        safe_msg = "Digest generation failed due to an internal error."
        if isinstance(session, AsyncSession):
            await session.rollback()
            refreshed_sched = await session.scalar(select(DigestSchedule).where(DigestSchedule.id == schedule_id))
            refreshed_run = (
                await session.scalar(select(DigestRun).where(DigestRun.id == persisted_run_id))
                if run_was_precreated and persisted_run_id is not None
                else None
            )
            if refreshed_sched is not None:
                refreshed_sched.last_run_status = DigestRunStatus.FAILED.value
            if refreshed_run is not None:
                refreshed_run.status = DigestRunStatus.FAILED
                refreshed_run.error_message = safe_msg
                refreshed_run.completed_at = failed_at
                digest_run = refreshed_run
            else:
                failed_run = DigestRun(
                    schedule_id=schedule_id,
                    status=DigestRunStatus.FAILED,
                    trigger=trigger,
                    error_message=safe_msg,
                    started_at=reference,
                    completed_at=failed_at,
                )
                session.add(failed_run)
                digest_run = failed_run
            await session.commit()
        else:
            schedule.last_run_status = DigestRunStatus.FAILED.value
            digest_run.status = DigestRunStatus.FAILED
            digest_run.error_message = safe_msg
            digest_run.completed_at = failed_at
            await session.commit()
        return digest_run


async def _run_digest_in_process(schedule_id: UUID, trigger: str, run_id: UUID | None) -> None:
    from app.db.session import SessionLocal

    async with SessionLocal() as session:
        try:
            await run_digest(session, schedule_id=schedule_id, trigger=trigger, run_id=run_id)
        except Exception:  # noqa: BLE001
            logger.exception("In-process digest execution failed for %s", schedule_id)


async def dispatch_digest_run(
    *,
    schedule_id: UUID,
    trigger: str = "manual",
    run_id: UUID | None = None,
    settings: Settings | None = None,
) -> None:
    resolved = settings or get_settings()
    mode = resolved.ingestion_worker_mode.lower()
    use_celery = mode == "celery" or (mode == "auto" and bool(resolved.resolved_celery_broker_url))
    if use_celery:
        try:
            from app.worker.tasks import run_digest_task

            await asyncio.to_thread(
                run_digest_task.delay,
                str(schedule_id),
                trigger,
                str(run_id) if run_id is not None else None,
            )
            return
        except Exception:  # noqa: BLE001
            logger.warning("Celery dispatch failed for digest %s; falling back to in-process", schedule_id, exc_info=True)

    task = asyncio.create_task(_run_digest_in_process(schedule_id, trigger, run_id))
    _BACKGROUND_DIGEST_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_DIGEST_TASKS.discard)


async def shutdown_digest_tasks() -> None:
    tasks = list(_BACKGROUND_DIGEST_TASKS)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
