from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import Settings, get_settings
from app.core.crypto import build_key_hint, decrypt_secret_payload, encrypt_secret_payload
from app.models.bin import Bin
from app.models.connector import (
    Connector,
    ConnectorSchedule,
    SyncRun,
    SyncRunStatus,
    SyncTrigger,
)
from app.models.ingestion_job import IngestionJob, IngestionStatus
from app.models.item import Item
from app.models.item_version import ItemVersion
from app.services.connectors.base import BaseConnector, ConnectorError, ExternalDocument
from app.services.connectors.registry import build_connector_from_model
from app.services.ingestion.vector_index import VectorIndex, build_vector_index
from app.services.ingestion.worker import dispatch_ingestion_job, schedule_ingestion_worker
from app.services.storage import ObjectStore, build_object_store

logger = logging.getLogger(__name__)
_BACKGROUND_SYNC_TASKS: set[asyncio.Task[object]] = set()
STALE_SYNC_TIMEOUT = timedelta(minutes=30)


def is_connector_sync_in_flight(connector: Connector, *, now: datetime | None = None) -> bool:
    if connector.last_sync_status not in {SyncRunStatus.QUEUED.value, SyncRunStatus.RUNNING.value}:
        return False
    reference = now or datetime.now(UTC)
    updated_at = getattr(connector, "updated_at", None)
    if updated_at is None:
        return True
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=UTC)
    return (reference - updated_at) < STALE_SYNC_TIMEOUT


async def shutdown_connector_syncs() -> None:
    tasks = list(_BACKGROUND_SYNC_TASKS)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def _store_binary_doc_async(
    *,
    object_store: ObjectStore,
    doc: ExternalDocument,
) -> str | None:
    if doc.file_bytes is None:
        return None
    return await object_store.put_async(source_name=doc.source_name, content=doc.file_bytes)


def _schedule_interval(schedule: ConnectorSchedule) -> timedelta | None:
    if schedule == ConnectorSchedule.HOURLY:
        return timedelta(hours=1)
    if schedule == ConnectorSchedule.DAILY:
        return timedelta(hours=24)
    return None


async def find_due_connector_ids(
    session: AsyncSession,
    *,
    now: datetime | None = None,
) -> list[UUID]:
    reference = now or datetime.now(UTC)
    connectors = list(
        await session.scalars(
            select(Connector).where(
                Connector.enabled.is_(True),
                Connector.sync_schedule != ConnectorSchedule.MANUAL,
            )
        )
    )
    due_ids: list[UUID] = []
    for connector in connectors:
        interval = _schedule_interval(connector.sync_schedule)
        if interval is None:
            continue
        if is_connector_sync_in_flight(connector, now=reference):
            # Skip connectors that already have a non-stale active sync in flight.
            continue
        if connector.last_synced_at is None or connector.last_synced_at <= (reference - interval):
            due_ids.append(connector.id)
    return due_ids


async def run_connector_sync(
    session: AsyncSession,
    *,
    connector_id: UUID,
    trigger: SyncTrigger = SyncTrigger.MANUAL,
    sync_run_id: UUID | None = None,
    connector_override: BaseConnector | None = None,
    vector_index: VectorIndex | None = None,
    object_store: ObjectStore | None = None,
    settings: Settings | None = None,
    schedule_ingestion: bool = True,
) -> SyncRun:
    resolved_settings = settings or get_settings()
    resolved_store = object_store or build_object_store(resolved_settings)
    resolved_index = vector_index or build_vector_index(resolved_settings)

    connector_stmt = (
        select(Connector)
        .where(Connector.id == connector_id)
        .options(selectinload(Connector.credential), selectinload(Connector.bin))
    )
    if isinstance(session, AsyncSession):
        connector_stmt = connector_stmt.with_for_update(of=Connector, skip_locked=True)
    connector = await session.scalar(connector_stmt)
    if connector is None:
        raise ConnectorError(f"Connector {connector_id} not found or already syncing.", retriable=True)
    if connector.bin is None:
        target_bin = await session.scalar(select(Bin).where(Bin.id == connector.bin_id))
    else:
        target_bin = connector.bin
    if target_bin is None:
        raise ConnectorError(f"Target bin {connector.bin_id} for connector {connector_id} not found.")

    now = datetime.now(UTC)
    if sync_run_id is None and is_connector_sync_in_flight(connector, now=now):
        raise ConnectorError(f"Connector {connector_id} already has an active sync in flight.", retriable=True)
    sync_run: SyncRun | None = None
    if sync_run_id is not None:
        sync_run = await session.scalar(select(SyncRun).where(SyncRun.id == sync_run_id))
    if sync_run is None:
        sync_run = SyncRun(
            connector_id=connector.id,
            status=SyncRunStatus.RUNNING,
            trigger=trigger,
            started_at=now,
        )
        session.add(sync_run)
        await session.flush()
    else:
        sync_run.status = SyncRunStatus.RUNNING
        sync_run.started_at = now

    connector.last_sync_status = SyncRunStatus.RUNNING.value
    connector.last_error = None
    # Commit RUNNING state before external network I/O so row locks aren't held across crawls
    # and the SyncRun audit row survives rollback on scheduled failure.
    await session.commit()

    queued_job_ids: list[UUID] = []
    pending_deletions: list[tuple[UUID, set[str]]] = []
    try:
        if connector_override is not None:
            client = connector_override
        else:
            credentials = (
                decrypt_secret_payload(connector.credential.encrypted_payload, settings=resolved_settings)
                if connector.credential is not None
                else {}
            )
            client = build_connector_from_model(
                connector,
                credentials=credentials,
                settings=resolved_settings,
            )

        fetch_result = await client.fetch_changes(cursor=connector.sync_cursor)

        existing_items = list(
            await session.scalars(
                select(Item).where(
                    Item.connector_id == connector.id,
                    Item.bin_id == connector.bin_id,
                )
            )
        )
        by_external_id: dict[str, Item] = {
            item.external_id: item for item in existing_items if item.external_id
        }

        owner_user_id = connector.created_by or target_bin.user_id
        added = 0
        updated = 0
        skipped = 0
        deleted = 0

        for doc in fetch_result.documents:
            doc_hash = doc.resolved_content_hash()
            existing = by_external_id.get(doc.external_id)

            existing_source_hash = (
                getattr(existing, "source_content_hash", None) or existing.content_hash
                if existing is not None
                else None
            )
            if existing is not None and existing.deleted_at is None and existing_source_hash == doc_hash:
                skipped += 1
                continue

            storage_path = await _store_binary_doc_async(
                object_store=resolved_store,
                doc=doc,
            )

            if existing is None:
                item = Item(
                    id=uuid4(),
                    user_id=owner_user_id,
                    bin_id=connector.bin_id,
                    connector_id=connector.id,
                    external_id=doc.external_id,
                    external_url=doc.external_url,
                    source_content_hash=doc_hash,
                    source_updated_at=doc.source_updated_at,
                    source_type=doc.source_type,
                    source_name=doc.source_name[:255],
                    media_type=doc.media_type,
                    storage_path=storage_path,
                    raw_text=doc.raw_text,
                    content_hash=None,
                    current_version=1,
                    change_note=f"Synced from {connector.provider.value}",
                )
                session.add(item)
                await session.flush()

                version = ItemVersion(
                    item_id=item.id,
                    version_number=1,
                    uploaded_by=owner_user_id,
                    source_name=item.source_name,
                    media_type=item.media_type,
                    storage_path=item.storage_path,
                    raw_text=item.raw_text,
                    content_hash=doc_hash,
                    change_note=item.change_note,
                    status="queued",
                )
                job = IngestionJob(
                    id=uuid4(),
                    user_id=owner_user_id,
                    bin_id=connector.bin_id,
                    item_id=item.id,
                    source_name=item.source_name,
                    status=IngestionStatus.QUEUED,
                    content_hash=doc_hash,
                    max_attempts=resolved_settings.ingestion_max_attempts,
                    queued_at=now,
                    next_attempt_at=now,
                )
                session.add(version)
                session.add(job)
                by_external_id[doc.external_id] = item
                queued_job_ids.append(job.id)
                added += 1
            else:
                # Supersede prior ready versions if present on a real AsyncSession.
                if isinstance(session, AsyncSession):
                    prior_versions = list(
                        await session.scalars(
                            select(ItemVersion).where(
                                ItemVersion.item_id == existing.id,
                                ItemVersion.status == "ready",
                            )
                        )
                    )
                    for prior in prior_versions:
                        prior.status = "superseded"

                next_version_number = (existing.current_version or 1) + 1
                existing.source_name = doc.source_name[:255]
                existing.media_type = doc.media_type
                existing.external_url = doc.external_url
                existing.source_content_hash = doc_hash
                existing.source_updated_at = doc.source_updated_at
                existing.deleted_at = None
                existing.raw_text = doc.raw_text
                if storage_path is not None:
                    existing.storage_path = storage_path
                existing.current_version = next_version_number
                existing.change_note = f"Synced from {connector.provider.value}"
                # Clear normalized content_hash so ingestion worker runs full re-embed & vector swap.
                existing.content_hash = None

                version = ItemVersion(
                    item_id=existing.id,
                    version_number=next_version_number,
                    uploaded_by=owner_user_id,
                    source_name=existing.source_name,
                    media_type=existing.media_type,
                    storage_path=existing.storage_path,
                    raw_text=existing.raw_text,
                    content_hash=doc_hash,
                    change_note=existing.change_note,
                    status="queued",
                )
                job = IngestionJob(
                    id=uuid4(),
                    user_id=owner_user_id,
                    bin_id=connector.bin_id,
                    item_id=existing.id,
                    source_name=existing.source_name,
                    status=IngestionStatus.QUEUED,
                    content_hash=doc_hash,
                    max_attempts=resolved_settings.ingestion_max_attempts,
                    queued_at=now,
                    next_attempt_at=now,
                )
                session.add(version)
                session.add(job)
                queued_job_ids.append(job.id)
                updated += 1

        for deleted_ext_id in fetch_result.deleted_external_ids:
            target_item = by_external_id.get(deleted_ext_id)
            if target_item is None or target_item.deleted_at is not None:
                continue
            paths_to_delete: set[str] = set()
            if target_item.storage_path:
                paths_to_delete.add(target_item.storage_path)
            if isinstance(session, AsyncSession):
                version_paths = list(
                    await session.scalars(
                        select(ItemVersion.storage_path).where(
                            ItemVersion.item_id == target_item.id,
                            ItemVersion.storage_path.is_not(None),
                        )
                    )
                )
                paths_to_delete.update(path for path in version_paths if path)
            pending_deletions.append((target_item.id, paths_to_delete))
            target_item.deleted_at = now
            target_item.raw_text = None
            target_item.storage_path = None
            target_item.chunk_count = 0
            deleted += 1

        completed_at = datetime.now(UTC)
        connector.sync_cursor = fetch_result.next_cursor
        connector.last_synced_at = completed_at
        connector.last_sync_status = SyncRunStatus.SUCCEEDED.value
        connector.last_error = None
        if fetch_result.updated_credentials and connector.credential is not None:
            try:
                connector.credential.encrypted_payload = encrypt_secret_payload(
                    fetch_result.updated_credentials,
                    settings=resolved_settings,
                )
                connector.credential.key_hint = build_key_hint(fetch_result.updated_credentials)
            except Exception:  # noqa: BLE001
                logger.warning("Failed persisting refreshed credentials for connector %s", connector.id, exc_info=True)

        sync_run.status = SyncRunStatus.SUCCEEDED
        sync_run.items_added = added
        sync_run.items_updated = updated
        sync_run.items_deleted = deleted
        sync_run.items_skipped = skipped
        sync_run.error_message = None
        sync_run.completed_at = completed_at

        await session.commit()

        # Perform vector/storage deletions only after DB tombstones commit so rollbacks never orphan active rows.
        failed_vector_deletes: list[str] = []
        for deleted_item_id, paths_to_delete in pending_deletions:
            deleted_ok = False
            for _attempt in range(2):
                try:
                    await resolved_index.delete_by_item_id(
                        namespace=target_bin.vector_namespace,
                        item_id=deleted_item_id,
                    )
                    deleted_ok = True
                    break
                except Exception:  # noqa: BLE001
                    logger.warning("Failed deleting vectors for tombstoned item %s", deleted_item_id, exc_info=True)
            if not deleted_ok:
                failed_vector_deletes.append(str(deleted_item_id))
            for path in paths_to_delete:
                try:
                    if hasattr(resolved_store, "delete_async"):
                        await resolved_store.delete_async(path)
                    else:
                        resolved_store.delete(path)
                except Exception:  # noqa: BLE001
                    logger.warning("Failed deleting stored file for tombstoned item %s", deleted_item_id, exc_info=True)
        if failed_vector_deletes:
            warning_msg = f"Vector cleanup failed for {len(failed_vector_deletes)} deleted item(s)."
            sync_run.error_message = warning_msg
            connector.last_error = warning_msg
            await session.commit()
    except Exception as exc:  # noqa: BLE001
        failed_at = datetime.now(UTC)
        is_domain_error = isinstance(exc, ConnectorError)
        safe_error_text = str(exc)[:1000] if is_domain_error else "Sync failed due to an internal error."
        if isinstance(session, AsyncSession):
            await session.rollback()
            refreshed_connector = await session.scalar(select(Connector).where(Connector.id == connector_id))
            refreshed_run = (
                await session.scalar(select(SyncRun).where(SyncRun.id == sync_run.id))
                if sync_run.id is not None
                else None
            )
            if refreshed_connector is not None:
                refreshed_connector.last_sync_status = SyncRunStatus.FAILED.value
                refreshed_connector.last_error = safe_error_text
            if refreshed_run is not None:
                refreshed_run.status = SyncRunStatus.FAILED
                refreshed_run.error_message = safe_error_text
                refreshed_run.completed_at = failed_at
                sync_run = refreshed_run
            await session.commit()
        else:
            connector.last_sync_status = SyncRunStatus.FAILED.value
            connector.last_error = safe_error_text
            sync_run.status = SyncRunStatus.FAILED
            sync_run.error_message = safe_error_text
            sync_run.completed_at = failed_at
            await session.commit()

        if isinstance(exc, ConnectorError) and exc.retriable:
            raise
        if is_domain_error:
            logger.warning("Connector sync failed for connector %s: %s", connector_id, safe_error_text)
        else:
            logger.exception("Unexpected internal error during connector sync for %s", connector_id)
        return sync_run

    if schedule_ingestion and queued_job_ids:
        need_local_worker = False
        for job_id in queued_job_ids:
            dispatched = await dispatch_ingestion_job(job_id, settings=resolved_settings)
            if not dispatched:
                need_local_worker = True
        if need_local_worker:
            await schedule_ingestion_worker(force=True)

    return sync_run


async def _run_connector_sync_in_process(
    connector_id: UUID,
    *,
    trigger: SyncTrigger,
    sync_run_id: UUID | None,
) -> None:
    from app.db.session import SessionLocal

    async with SessionLocal() as session:
        try:
            await run_connector_sync(
                session,
                connector_id=connector_id,
                trigger=trigger,
                sync_run_id=sync_run_id,
            )
        except Exception:  # noqa: BLE001
            logger.exception("In-process connector sync failed for %s", connector_id)


async def dispatch_connector_sync(
    *,
    connector_id: UUID,
    trigger: SyncTrigger = SyncTrigger.MANUAL,
    sync_run_id: UUID | None = None,
    settings: Settings | None = None,
) -> None:
    resolved = settings or get_settings()
    mode = resolved.ingestion_worker_mode.lower()
    use_celery = mode == "celery" or (mode == "auto" and bool(resolved.resolved_celery_broker_url))
    if use_celery:
        try:
            from app.worker.tasks import sync_connector_task

            await asyncio.to_thread(
                sync_connector_task.delay,
                str(connector_id),
                trigger.value,
                str(sync_run_id) if sync_run_id is not None else None,
            )
            return
        except Exception:  # noqa: BLE001
            logger.warning(
                "Celery dispatch unavailable for connector %s; falling back to in-process task",
                connector_id,
                exc_info=True,
            )

    task = asyncio.create_task(
        _run_connector_sync_in_process(
            connector_id,
            trigger=trigger,
            sync_run_id=sync_run_id,
        )
    )
    _BACKGROUND_SYNC_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_SYNC_TASKS.discard)
