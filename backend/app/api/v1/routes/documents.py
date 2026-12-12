"""Document library, versioning, preview, replacement, and deletion routes.

All content follows the containing bin's live ACL.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.core.config import get_settings
from app.core.errors import NotFoundError
from app.db.session import get_db_session
from app.models.ingestion_job import IngestionStatus
from app.models.item import Item
from app.models.user import User
from app.services.authorization import require_bin_access
from app.services.documents import (
    delete_document as delete_document_service,
    get_document_preview,
    list_bin_documents,
    replace_document_upload,
)
from app.services.ingestion.worker import dispatch_ingestion_job, schedule_ingestion_worker
from app.services.storage import build_object_store

router = APIRouter(prefix="/bins/{bin_id}/documents", tags=["documents"])


class DocumentReplaceAcceptedResponse(BaseModel):
    job_id: UUID
    item_id: UUID
    bin_id: UUID
    version: int
    status: IngestionStatus
    attempt_count: int
    max_attempts: int


def stored_path(item: Item) -> Path:
    if not item.storage_path:
        raise NotFoundError(message="Original file is unavailable")
    resolved = build_object_store(get_settings()).resolve_local_path(item.storage_path)
    if resolved is None:
        raise NotFoundError(message="Original file is unavailable")
    return resolved


@router.get("")
async def list_documents(
    bin_id: UUID,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
) -> list[dict[str, Any]]:
    await require_bin_access(session, bin_id=bin_id, user_id=current_user.id)
    return await list_bin_documents(session, bin_id=bin_id, offset=offset, limit=limit)


@router.get("/{item_id}/preview")
async def preview_document(
    bin_id: UUID,
    item_id: UUID,
    chunk_id: str | None = Query(default=None),
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    await require_bin_access(session, bin_id=bin_id, user_id=current_user.id)
    return await get_document_preview(session, bin_id=bin_id, item_id=item_id, chunk_id=chunk_id)


@router.post(
    "/{item_id}/replace",
    response_model=DocumentReplaceAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def replace_document(
    bin_id: UUID,
    item_id: UUID,
    file: UploadFile = File(...),
    change_note: str | None = Form(default=None),
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> DocumentReplaceAcceptedResponse:
    settings = get_settings()
    max_bytes = settings.upload_max_mb * 1024 * 1024
    source_name = file.filename or f"replacement-{uuid4().hex}.txt"
    content = await file.read(max_bytes + 1)

    queued = await replace_document_upload(
        session,
        user=current_user,
        bin_id=bin_id,
        item_id=item_id,
        source_name=source_name,
        content_type=file.content_type,
        content=content,
        change_note=change_note,
        settings=settings,
    )
    if not await dispatch_ingestion_job(queued.job.id):
        await schedule_ingestion_worker()

    return DocumentReplaceAcceptedResponse(
        job_id=queued.job.id,
        item_id=queued.item.id,
        bin_id=queued.job.bin_id,
        version=queued.item.current_version or 1,
        status=queued.job.status,
        attempt_count=queued.job.attempt_count,
        max_attempts=queued.job.max_attempts,
    )


@router.delete("/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(
    bin_id: UUID,
    item_id: UUID,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> None:
    await delete_document_service(session, user=current_user, bin_id=bin_id, item_id=item_id)


@router.get("/{item_id}/download")
async def download_document(
    bin_id: UUID,
    item_id: UUID,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> Response:
    await require_bin_access(session, bin_id=bin_id, user_id=current_user.id)
    item = await session.scalar(
        select(Item).where(Item.id == item_id, Item.bin_id == bin_id, Item.deleted_at.is_(None))
    )
    if item is None:
        raise NotFoundError(message="Document not found")
    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    if item.raw_text is not None:
        # Content-Disposition always forces a download; never execute uploaded HTML/SVG.
        return Response(
            item.raw_text,
            media_type="text/plain",
            headers={**headers, "Content-Disposition": "attachment; filename=document.txt"},
        )
    if not item.storage_path:
        raise NotFoundError(message="Document file not found")

    store = build_object_store(get_settings())
    local_path = store.resolve_local_path(item.storage_path)
    if local_path is not None:
        if not local_path.exists():
            raise NotFoundError(message="Document file not found")
        return FileResponse(
            local_path,
            media_type="application/octet-stream",
            filename=Path(item.source_name).name,
            headers=headers,
        )
    try:
        raw_bytes = await store.get_async(item.storage_path)
    except FileNotFoundError as exc:
        raise NotFoundError(message="Document file not found") from exc
    safe_filename = Path(item.source_name).name.replace('"', "").replace("\r", "").replace("\n", "") or "document.bin"
    return Response(
        content=raw_bytes,
        media_type="application/octet-stream",
        headers={**headers, "Content-Disposition": f'attachment; filename="{safe_filename}"'},
    )
