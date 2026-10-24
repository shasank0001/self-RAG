"""Queue existing sources for rebuilding vectors after an ingestion format change."""
from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select

from app.core.config import get_settings
from app.db.session import SessionLocal
from app.models.bin import Bin
from app.models.ingestion_job import IngestionJob, IngestionStatus
from app.models.item import Item


async def reindex(bin_id: UUID | None) -> int:
    async with SessionLocal() as session:
        query = select(Bin).with_for_update()
        if bin_id is not None:
            query = query.where(Bin.id == bin_id)
        records = list((await session.execute(query)).scalars())
        if bin_id is not None and not records:
            raise RuntimeError(f"Bin {bin_id} was not found")
        count = 0
        now = datetime.now(UTC)
        for record in records:
            if not all((record.embedding_provider, record.embedding_model, record.embedding_dimensions)):
                raise RuntimeError(f"Bin {record.id} needs an embedding configuration before reindexing")
            busy = await session.execute(select(IngestionJob.id).where(
                IngestionJob.bin_id == record.id,
                IngestionJob.status.in_([IngestionStatus.QUEUED, IngestionStatus.RUNNING]),
            ).limit(1))
            if busy.scalar_one_or_none() is not None:
                raise RuntimeError(f"Bin {record.id} already has pending ingestion; retry after it finishes")
            items = list((await session.execute(select(Item).where(Item.bin_id == record.id))).scalars())
            for item in items:
                item.last_ingested_at = None
                session.add(IngestionJob(
                    user_id=item.user_id, bin_id=record.id, item_id=item.id, source_name=item.source_name,
                    status=IngestionStatus.QUEUED, attempt_count=0,
                    max_attempts=get_settings().ingestion_max_attempts, queued_at=now, next_attempt_at=now,
                ))
                count += 1
        await session.commit()
        return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    targets = parser.add_mutually_exclusive_group(required=True)
    targets.add_argument("--bin-id", type=UUID)
    targets.add_argument("--all", action="store_true")
    args = parser.parse_args()
    print(f"Queued {asyncio.run(reindex(args.bin_id))} items; the running backend worker will process them")
