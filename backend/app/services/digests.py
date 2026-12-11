from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import Settings, get_settings
from app.models.bin import Bin
from app.models.document_chunk import DocumentChunk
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
    excerpts_by_item: dict[UUID, str] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    excerpts = excerpts_by_item or {}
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
    for index, (item, bin_title) in enumerate(items, start=1):
        version = getattr(item, "current_version", 1) or 1
        updated_str = (item.updated_at or window_end).strftime("%Y-%m-%d %H:%M UTC")
        change_note = getattr(item, "change_note", None)
        raw_excerpt = excerpts.get(item.id) or item.raw_text or ""
        excerpt = ""
        if raw_excerpt:
            snippet = " ".join(raw_excerpt.strip().split())
            excerpt = f" — {snippet[:220]}…" if len(snippet) > 220 else f" — {snippet}"
        note_suffix = f" ({change_note})" if change_note else ""
        lines.append(
            f"- [{index}] **{item.source_name}** (`v{version}`, *{bin_title}*, updated {updated_str}){note_suffix}{excerpt}"
        )
        citations.append(
            {
                "index": index,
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


async def _load_item_chunk_excerpts(
    session: AsyncSession,
    *,
    item_ids: list[UUID],
) -> dict[UUID, str]:
    if not item_ids:
        return {}
    chunk_rows = list(
        await session.scalars(
            select(DocumentChunk)
            .where(
                DocumentChunk.item_id.in_(item_ids),
                DocumentChunk.chunk_index < 3,
            )
            .order_by(DocumentChunk.item_id.asc(), DocumentChunk.chunk_index.asc())
        )
    )
    grouped: dict[UUID, list[str]] = {}
    for row in chunk_rows:
        if row.item_id is None or not row.chunk_text:
            continue
        bucket = grouped.setdefault(row.item_id, [])
        if len(bucket) < 2:
            bucket.append(" ".join(row.chunk_text.strip().split()))
    return {item_id: " ".join(parts)[:1200] for item_id, parts in grouped.items() if parts}


_STALE_DIGEST_RUN_TIMEOUT = timedelta(minutes=30)


@dataclass(slots=True)
class _DigestItemSnapshot:
    id: UUID
    source_name: str
    current_version: int
    change_note: str
    raw_text: str
    bin_title: str


async def _synthesize_digest_with_llm(
    *,
    schedule_name: str,
    cadence: DigestCadence,
    window_start: datetime,
    window_end: datetime,
    items: Sequence[tuple[Item, str] | _DigestItemSnapshot],
    excerpts_by_item: dict[UUID, str],
    citations: list[dict[str, Any]],
    settings: Settings,
    llm_router: Any | None = None,
) -> str | None:
    if not items:
        return None

    import httpx

    from app.core.pipeline_config import load_pipeline_config
    from app.pipeline.state import ProviderMessage
    from app.router.llm_router import LLMRouter, RouterCallError

    router = llm_router or LLMRouter(settings=settings, pipeline_config=load_pipeline_config(settings))
    source_blocks: list[str] = []
    for idx, entry in enumerate(items[:25], start=1):
        if isinstance(entry, _DigestItemSnapshot):
            item_id = entry.id
            source_name = entry.source_name
            version = entry.current_version
            note = entry.change_note
            raw_text = entry.raw_text
            bin_title = entry.bin_title
        else:
            item, bin_title = entry
            item_id = item.id
            source_name = item.source_name
            version = getattr(item, "current_version", 1) or 1
            note = getattr(item, "change_note", None) or "updated"
            raw_text = item.raw_text or ""
        body = excerpts_by_item.get(item_id) or raw_text[:1000]
        clean_body = " ".join(body.strip().split())[:800] if body else "(no extracted text preview)"
        source_blocks.append(
            f"[{idx}] {source_name} (v{version}, bin: {bin_title}, note: {note})\n{clean_body}"
        )

    messages = [
        ProviderMessage(
            role="system",
            content=(
                "You are an engineering knowledge curator writing a concise, factual Markdown digest.\n"
                "Use ONLY the provided document excerpts. Do not invent facts.\n"
                "Structure your response with these exact Markdown headings:\n"
                "## Executive Summary\n"
                "## Key Changes by Topic\n"
                "## Action Items & Highlights\n"
                "Cite documents inline using bracketed numbers like [1], [2] matching the provided sources."
            ),
        ),
        ProviderMessage(
            role="user",
            content=(
                f"Digest: {schedule_name} ({cadence.value})\n"
                f"Window: {window_start.strftime('%Y-%m-%d %H:%M UTC')} to {window_end.strftime('%Y-%m-%d %H:%M UTC')}\n\n"
                "Changed documents:\n\n" + "\n\n".join(source_blocks)
            ),
        ),
    ]
    try:
        result = await router.call_node(node_name="answer_generator", messages=messages, timeout_ms=20000)
    except (RouterCallError, httpx.HTTPError, OSError, TimeoutError, ValueError) as exc:
        logger.warning("LLM digest synthesis failed (%s); falling back to deterministic markdown", exc)
        return None

    synthesized = (result.content or "").strip()
    if not synthesized:
        return None

    header = [
        f"# {schedule_name}",
        "",
        f"- **Cadence:** {cadence.value.capitalize()}",
        f"- **Window:** {window_start.strftime('%Y-%m-%d %H:%M UTC')} → {window_end.strftime('%Y-%m-%d %H:%M UTC')}",
        f"- **Documents changed:** {len(items)}",
        "",
        synthesized,
        "",
        "## Referenced Documents",
        "",
    ]
    for cite in citations:
        header.append(
            f"- [{cite['index']}] **{cite['item_name']}** (`v{cite['version']}`, *{cite['bin_title']}*)"
        )
    return "\n".join(header)


async def run_digest(
    session: AsyncSession,
    *,
    schedule_id: UUID,
    trigger: str = "manual",
    run_id: UUID | None = None,
    now: datetime | None = None,
    llm_router: Any | None = None,
    settings: Settings | None = None,
) -> DigestRun:
    resolved_settings = settings or get_settings()
    reference = now or datetime.now(UTC)
    stmt = select(DigestSchedule).where(DigestSchedule.id == schedule_id).options(selectinload(DigestSchedule.bin))
    if isinstance(session, AsyncSession):
        stmt = stmt.with_for_update(of=DigestSchedule, skip_locked=True)
    schedule = await session.scalar(stmt)
    if schedule is None:
        raise RuntimeError(f"Digest schedule {schedule_id} not found or already running.")

    # Guard against concurrent duplicate execution once the claim commit releases FOR UPDATE.
    if isinstance(session, AsyncSession):
        active_run_stmt = select(DigestRun.id).where(
            DigestRun.schedule_id == schedule.id,
            DigestRun.status == DigestRunStatus.RUNNING,
            DigestRun.started_at >= reference - _STALE_DIGEST_RUN_TIMEOUT,
        )
        if run_id is not None:
            active_run_stmt = active_run_stmt.where(DigestRun.id != run_id)
        if await session.scalar(active_run_stmt.limit(1)) is not None:
            raise RuntimeError(f"Digest schedule {schedule_id} already has an active run.")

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
    schedule.updated_at = reference

    # Snapshot schedule fields and commit the claim transaction immediately so the
    # FOR UPDATE row lock is released before running slow LLM synthesis.
    schedule_name = schedule.name
    schedule_cadence = schedule.cadence
    schedule_last_run_at = schedule.last_run_at
    schedule_workspace_id = schedule.workspace_id
    schedule_bin_id = schedule.bin_id
    schedule_created_by = schedule.created_by

    await session.flush()
    persisted_run_id = digest_run.id
    await session.commit()

    try:
        window_end = reference
        is_first_run = schedule_last_run_at is None
        window_start = schedule_last_run_at or (reference - _cadence_interval(schedule_cadence))

        ws_clause = (
            Bin.workspace_id == schedule_workspace_id
            if schedule_workspace_id is not None
            else Bin.workspace_id.is_(None)
        )
        bin_stmt = select(Bin).where(ws_clause, bin_access_clause(schedule_created_by))
        if schedule_bin_id is not None:
            bin_stmt = bin_stmt.where(Bin.id == schedule_bin_id)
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

        excerpts_by_item = await _load_item_chunk_excerpts(
            session,
            item_ids=[item.id for item, _ in items_with_bins],
        )
        markdown, citations = build_digest_markdown(
            schedule_name=schedule_name,
            cadence=schedule_cadence,
            window_start=window_start,
            window_end=window_end,
            items=items_with_bins,
            excerpts_by_item=excerpts_by_item,
        )
        item_snapshots = [
            _DigestItemSnapshot(
                id=item.id,
                source_name=item.source_name,
                current_version=getattr(item, "current_version", 1) or 1,
                change_note=getattr(item, "change_note", None) or "updated",
                raw_text=item.raw_text or "",
                bin_title=bin_title,
            )
            for item, bin_title in items_with_bins
        ]
        # End the read-only transaction before calling the external LLM so no DB
        # transaction or row lock remains open across network I/O.
        if isinstance(session, AsyncSession):
            await session.rollback()

        synthesized_markdown = await _synthesize_digest_with_llm(
            schedule_name=schedule_name,
            cadence=schedule_cadence,
            window_start=window_start,
            window_end=window_end,
            items=item_snapshots,
            excerpts_by_item=excerpts_by_item,
            citations=citations,
            settings=resolved_settings,
            llm_router=llm_router,
        )
        if synthesized_markdown:
            markdown = synthesized_markdown

        completed_at = datetime.now(UTC)
        if isinstance(session, AsyncSession):
            reloaded_run = await session.scalar(select(DigestRun).where(DigestRun.id == persisted_run_id))
            reloaded_sched = await session.scalar(select(DigestSchedule).where(DigestSchedule.id == schedule_id))
            if reloaded_run is not None:
                digest_run = reloaded_run
            if reloaded_sched is not None:
                schedule = reloaded_sched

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
                if persisted_run_id is not None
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
