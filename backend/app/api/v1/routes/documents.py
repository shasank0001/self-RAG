"""Read-only document library. All content follows the containing bin's live ACL."""

from pathlib import Path
from uuid import UUID
from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import FileResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.core.config import get_settings
from app.core.errors import NotFoundError
from app.db.session import get_db_session
from app.models.item import Item
from app.models.ingestion_job import IngestionJob
from app.models.user import User
from app.services.authorization import require_bin_access

router = APIRouter(prefix="/bins/{bin_id}/documents", tags=["documents"])


def stored_path(item: Item) -> Path:
    if not item.storage_path:
        raise NotFoundError(message="Original file is unavailable")
    path = Path(item.storage_path).resolve()
    root = Path(get_settings().ingestion_storage_dir).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise NotFoundError(message="Original file is unavailable")
    return path


@router.get("")
async def list_documents(
    bin_id: UUID,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
) -> list[dict[str, Any]]:
    await require_bin_access(session, bin_id=bin_id, user_id=current_user.id)
    items = list(
        await session.scalars(
            select(Item)
            .where(Item.bin_id == bin_id)
            .order_by(Item.created_at.desc(), Item.id)
            .offset(offset)
            .limit(limit)
        )
    )
    result = []
    for item in items:
        job = await session.scalar(
            select(IngestionJob)
            .where(IngestionJob.item_id == item.id)
            .order_by(IngestionJob.created_at.desc())
            .limit(1)
        )
        result.append(
            {
                "id": item.id,
                "name": item.source_name,
                "uploaded_by": item.user_id,
                "created_at": item.created_at,
                "chunk_count": item.chunk_count,
                "status": job.status if job else "unknown",
                "last_error": job.last_error if job else None,
            }
        )
    return result


@router.get("/{item_id}/download")
async def download_document(
    bin_id: UUID,
    item_id: UUID,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> Response:
    await require_bin_access(session, bin_id=bin_id, user_id=current_user.id)
    item = await session.scalar(select(Item).where(Item.id == item_id, Item.bin_id == bin_id))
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
    return FileResponse(
        stored_path(item), media_type="application/octet-stream", filename=Path(item.source_name).name, headers=headers
    )
