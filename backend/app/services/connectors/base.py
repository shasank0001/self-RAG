from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from typing import Any, Protocol

from app.models.item import ItemSourceType


class ConnectorError(RuntimeError):
    """Domain error raised by data connectors during validation or incremental sync."""

    def __init__(
        self,
        message: str,
        *,
        retriable: bool = False,
        status_code: int | None = None,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message)
        self.retriable = retriable
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


@dataclass(slots=True)
class ExternalDocument:
    external_id: str
    source_name: str
    source_type: ItemSourceType
    raw_text: str | None = None
    file_bytes: bytes | None = None
    media_type: str = "text/markdown"
    external_url: str | None = None
    source_updated_at: datetime | None = None
    content_hash: str | None = None

    def resolved_content_hash(self) -> str:
        if self.content_hash:
            return self.content_hash
        if self.raw_text is not None:
            return sha256(self.raw_text.encode("utf-8")).hexdigest()
        if self.file_bytes is not None:
            return sha256(self.file_bytes).hexdigest()
        return sha256(f"{self.external_id}:{self.source_name}".encode("utf-8")).hexdigest()


@dataclass(slots=True)
class FetchResult:
    documents: list[ExternalDocument] = field(default_factory=list)
    deleted_external_ids: list[str] = field(default_factory=list)
    next_cursor: str | None = None
    updated_credentials: dict[str, Any] | None = None


class BaseConnector(Protocol):
    async def validate_credentials(self) -> None:
        ...

    async def fetch_changes(self, cursor: str | None = None) -> FetchResult:
        ...
