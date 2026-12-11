from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.errors import BadRequestError, NotFoundError
from app.models.bin import Bin
from app.models.document_chunk import DocumentChunk
from app.models.ingestion_job import IngestionJob
from app.models.item import Item, ItemSourceType
from app.models.item_version import ItemVersion
from app.models.user import User
from app.services.authorization import require_bin_access
from app.services.ingestion.errors import ParserUnsupportedTypeError
from app.services.ingestion.parsers import ParsePayload, ParserFactory
from app.services.ingestion.service import (
    QueuedIngestionResult,
    _create_job,
    persist_uploaded_file_async,
)
from app.services.ingestion.vector_index import build_vector_index
from app.services.storage import build_object_store
from app.services.workspaces import audit, lock_workspace


@dataclass(slots=True)
class PreviewChunk:
    chunk_id: str
    chunk_index: int
    text: str


async def list_bin_documents(
    session: AsyncSession,
    *,
    bin_id: UUID,
    offset: int = 0,
    limit: int = 50,
) -> list[dict[str, Any]]:
    items = list(
        await session.scalars(
            select(Item)
            .where(Item.bin_id == bin_id, Item.deleted_at.is_(None))
            .order_by(Item.created_at.desc(), Item.id)
            .offset(offset)
            .limit(limit)
        )
    )
    latest_jobs: dict[UUID, IngestionJob] = {}
    if items:
        item_ids = [item.id for item in items]
        jobs = list(
            await session.scalars(
                select(IngestionJob)
                .where(IngestionJob.item_id.in_(item_ids))
                .order_by(IngestionJob.item_id, IngestionJob.created_at.desc())
            )
        )
        for job in jobs:
            if job.item_id is not None and job.item_id not in latest_jobs:
                latest_jobs[job.item_id] = job

    result: list[dict[str, Any]] = []
    for item in items:
        latest_job = latest_jobs.get(item.id)
        result.append(
            {
                "id": item.id,
                "name": item.source_name,
                "uploaded_by": item.user_id,
                "created_at": item.created_at,
                "updated_at": item.updated_at,
                "chunk_count": item.chunk_count,
                "version": item.current_version or 1,
                "change_note": item.change_note,
                "media_type": item.media_type,
                "source_type": item.source_type.value,
                "status": latest_job.status if latest_job else "unknown",
                "last_error": latest_job.last_error if latest_job else None,
            }
        )
    return result


async def get_document_preview(
    session: AsyncSession,
    *,
    bin_id: UUID,
    item_id: UUID,
    chunk_id: str | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    resolved_settings = settings or get_settings()
    item = await session.scalar(
        select(Item).where(Item.id == item_id, Item.bin_id == bin_id, Item.deleted_at.is_(None))
    )
    if item is None:
        raise NotFoundError(message="Document not found")

    latest_job = await session.scalar(
        select(IngestionJob)
        .where(IngestionJob.item_id == item.id)
        .order_by(IngestionJob.created_at.desc())
        .limit(1)
    )

    chunks_rows = list(
        await session.scalars(
            select(DocumentChunk)
            .where(DocumentChunk.item_id == item.id)
            .order_by(DocumentChunk.chunk_index.asc())
            .limit(200)
        )
    )
    chunks: list[dict[str, Any]] = [
        {"chunk_id": row.id, "chunk_index": row.chunk_index, "text": row.chunk_text}
        for row in chunks_rows
    ]

    if not chunks:
        fallback_text = await asyncio.to_thread(_extract_fallback_preview_text, item, resolved_settings)
        if fallback_text:
            chunks = [{"chunk_id": f"{item.id}:0:preview", "chunk_index": 0, "text": fallback_text}]

    version_rows = list(
        await session.scalars(
            select(ItemVersion)
            .where(ItemVersion.item_id == item.id)
            .order_by(ItemVersion.version_number.desc())
            .limit(25)
        )
    )
    versions = [
        {
            "id": row.id,
            "version_number": row.version_number,
            "source_name": row.source_name,
            "uploaded_by": row.uploaded_by,
            "chunk_count": row.chunk_count,
            "change_note": row.change_note,
            "status": row.status,
            "created_at": row.created_at,
        }
        for row in version_rows
    ]
    if not versions:
        versions = [
            {
                "id": item.id,
                "version_number": item.current_version or 1,
                "source_name": item.source_name,
                "uploaded_by": item.user_id,
                "chunk_count": item.chunk_count,
                "change_note": item.change_note,
                "status": "ready" if item.last_ingested_at else (latest_job.status.value if latest_job else "queued"),
                "created_at": item.created_at,
            }
        ]

    return {
        "id": item.id,
        "bin_id": item.bin_id,
        "name": item.source_name,
        "source_type": item.source_type.value,
        "media_type": item.media_type,
        "version": item.current_version or 1,
        "change_note": item.change_note,
        "uploaded_by": item.user_id,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
        "chunk_count": item.chunk_count,
        "status": latest_job.status.value if latest_job else "unknown",
        "last_error": latest_job.last_error if latest_job else None,
        "highlighted_chunk_id": chunk_id,
        "chunks": chunks,
        "versions": versions,
    }


def _extract_fallback_preview_text(item: Item, settings: Settings) -> str:
    if item.raw_text:
        return item.raw_text[:20_000]
    if not item.storage_path:
        return ""
    store = build_object_store(settings)
    try:
        file_bytes = store.get(item.storage_path)
    except FileNotFoundError:
        return ""
    try:
        payload = ParsePayload(
            source_name=item.source_name,
            source_type=item.source_type,
            media_type=item.media_type,
            raw_text=None,
            file_bytes=file_bytes,
        )
        parsed = ParserFactory.create_parser(payload).parse(payload)
        return parsed.normalized_text[:20_000]
    except Exception:
        return ""


async def replace_document_upload(
    session: AsyncSession,
    *,
    user: User,
    bin_id: UUID,
    item_id: UUID,
    source_name: str,
    content_type: str | None,
    content: bytes,
    change_note: str | None = None,
    settings: Settings | None = None,
) -> QueuedIngestionResult:
    resolved = settings or get_settings()
    max_bytes = resolved.upload_max_mb * 1024 * 1024
    if not content:
        raise BadRequestError(code="empty_upload", message="Uploaded file is empty")
    if len(content) > max_bytes:
        raise BadRequestError(
            code="upload_too_large",
            message=f"Uploaded file exceeds {resolved.upload_max_mb}MB limit",
        )

    try:
        media_type = ParserFactory.resolve_upload_media_type(source_name=source_name, media_type=content_type)
    except ParserUnsupportedTypeError as exc:
        raise BadRequestError(code=exc.code, message=exc.message) from exc

    bin_record = await require_bin_access(session, bin_id=bin_id, user_id=user.id, write=True)
    if bin_record.workspace_id:
        await lock_workspace(session, bin_record.workspace_id, user.id, admin=False)
    await session.execute(select(Bin.id).where(Bin.id == bin_id).with_for_update(read=True))
    bin_record = await require_bin_access(session, bin_id=bin_id, user_id=user.id, write=True)

    item = await session.scalar(
        select(Item)
        .where(Item.id == item_id, Item.bin_id == bin_id, Item.deleted_at.is_(None))
        .with_for_update()
    )
    if item is None:
        raise NotFoundError(message="Document not found")

    storage_path = await persist_uploaded_file_async(source_name=source_name, content=content, settings=resolved)
    normalized_note = change_note.strip()[:500] if change_note and change_note.strip() else None

    try:
        next_version = (item.current_version or 1) + 1
        item.source_type = ItemSourceType.UPLOAD
        item.source_name = source_name
        item.media_type = media_type
        item.storage_path = storage_path
        item.raw_text = None
        item.content_hash = None
        item.last_ingested_at = None
        item.current_version = next_version
        item.change_note = normalized_note
        item.updated_at = datetime.now(UTC)

        session.add(
            ItemVersion(
                item_id=item.id,
                version_number=next_version,
                uploaded_by=user.id,
                source_name=source_name,
                media_type=media_type,
                storage_path=storage_path,
                change_note=normalized_note,
                status="queued",
            )
        )

        job = _create_job(
            user_id=user.id,
            bin_id=bin_record.id,
            item_id=item.id,
            source_name=source_name,
            max_attempts=resolved.ingestion_max_attempts,
        )
        session.add(job)

        if bin_record.workspace_id:
            audit(
                session,
                bin_record.workspace_id,
                user.id,
                "document.replaced",
                "item",
                item.id,
                bin_id=str(bin_id),
                version=next_version,
            )

        await session.commit()
        await session.refresh(item)
        await session.refresh(job)
        return QueuedIngestionResult(item=item, job=job)
    except Exception:
        await build_object_store(resolved).delete_async(storage_path)
        raise


async def update_document_text_version(
    session: AsyncSession,
    *,
    user_id: UUID,
    bin_id: UUID,
    item_id: UUID,
    text: str,
    mode: Literal["append", "replace"] = "append",
    change_note: str | None = None,
    settings: Settings | None = None,
) -> QueuedIngestionResult:
    """Append to or replace a document's text as a new version (v{n+1}) and queue re-ingestion."""
    resolved = settings or get_settings()
    cleaned = text.strip()
    if not cleaned:
        raise BadRequestError(code="invalid_text", message="Text payload must not be empty")

    item = await session.scalar(
        select(Item)
        .where(Item.id == item_id, Item.bin_id == bin_id, Item.deleted_at.is_(None))
        .with_for_update()
    )
    if item is None:
        raise NotFoundError(message="Document not found")

    if (
        item.source_type == ItemSourceType.UPLOAD
        and item.storage_path
        and not (item.media_type or "").lower().startswith("text/")
    ):
        raise BadRequestError(
            code="append_unsupported_for_binary",
            message="Appending text is only supported for text/markdown documents, not binary uploaded files.",
        )

    max_text_bytes = max(512_000, int(resolved.upload_max_mb) * 1024 * 1024)
    if len(cleaned.encode("utf-8")) > max_text_bytes:
        raise BadRequestError(
            code="text_too_large",
            message=f"Text payload exceeds maximum size limit ({max_text_bytes} bytes).",
        )

    if mode == "append":
        existing = (item.raw_text or "").strip()
        if not existing:
            chunk_rows = list(
                await session.scalars(
                    select(DocumentChunk)
                    .where(DocumentChunk.item_id == item.id)
                    .order_by(DocumentChunk.chunk_index.asc())
                    .limit(500)
                )
            )
            if chunk_rows:
                existing = "\n\n".join(row.chunk_text for row in chunk_rows if row.chunk_text).strip()
            else:
                existing = (await asyncio.to_thread(_extract_fallback_preview_text, item, resolved)).strip()
        combined_text = f"{existing}\n\n{cleaned}" if existing else cleaned
    else:
        combined_text = cleaned

    if len(combined_text.encode("utf-8")) > max_text_bytes:
        raise BadRequestError(
            code="text_too_large",
            message=f"Combined document text exceeds maximum size limit ({max_text_bytes} bytes).",
        )

    next_version = (item.current_version or 1) + 1
    normalized_note = change_note.strip()[:500] if change_note and change_note.strip() else None
    media_type = "text/markdown" if item.source_name.lower().endswith(".md") else "text/plain"

    item.source_type = ItemSourceType.TEXT
    item.media_type = media_type
    item.raw_text = combined_text
    item.storage_path = None
    item.content_hash = None
    item.last_ingested_at = None
    item.current_version = next_version
    item.change_note = normalized_note
    item.updated_at = datetime.now(UTC)

    session.add(
        ItemVersion(
            item_id=item.id,
            version_number=next_version,
            uploaded_by=user_id,
            source_name=item.source_name,
            media_type=media_type,
            raw_text=combined_text,
            change_note=normalized_note,
            status="queued",
        )
    )

    job = _create_job(
        user_id=user_id,
        bin_id=bin_id,
        item_id=item.id,
        source_name=item.source_name,
        max_attempts=resolved.ingestion_max_attempts,
    )
    session.add(job)

    await session.commit()
    await session.refresh(item)
    await session.refresh(job)
    return QueuedIngestionResult(item=item, job=job)


async def delete_document(
    session: AsyncSession,
    *,
    user: User,
    bin_id: UUID,
    item_id: UUID,
    settings: Settings | None = None,
) -> None:
    resolved = settings or get_settings()
    bin_record = await require_bin_access(session, bin_id=bin_id, user_id=user.id, write=True)
    if bin_record.workspace_id:
        await lock_workspace(session, bin_record.workspace_id, user.id, admin=False)

    # Lock bin exclusively (same order as bin deletion) to serialize with in-flight ingestion.
    await session.execute(select(Bin.id).where(Bin.id == bin_id).with_for_update())
    bin_record = await require_bin_access(session, bin_id=bin_id, user_id=user.id, write=True)

    item = await session.scalar(
        select(Item)
        .where(Item.id == item_id, Item.bin_id == bin_id, Item.deleted_at.is_(None))
        .with_for_update()
    )
    if item is None:
        raise NotFoundError(message="Document not found")

    version_paths = list(
        await session.scalars(
            select(ItemVersion.storage_path).where(
                ItemVersion.item_id == item.id,
                ItemVersion.storage_path.is_not(None),
            )
        )
    )
    all_paths = {path for path in [item.storage_path, *version_paths] if path}

    # Purge vectors first so a vector-store failure keeps the document retryable.
    await build_vector_index(resolved).delete_by_item_id(
        namespace=bin_record.vector_namespace,
        item_id=item.id,
    )

    store = build_object_store(resolved)
    for path in all_paths:
        await store.delete_async(path)

    if bin_record.workspace_id:
        audit(
            session,
            bin_record.workspace_id,
            user.id,
            "document.deleted",
            "item",
            item.id,
            bin_id=str(bin_id),
            source_name=item.source_name,
        )

    await session.delete(item)
    await session.commit()
