from __future__ import annotations

import re
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

SourceTypeFilter = Literal["upload", "text", "web", "notion", "gdrive"]

_FILENAME_RE = re.compile(
    r"(?:`|\b)([A-Za-z0-9][A-Za-z0-9._-]{1,180}\.(?:md|pdf|txt|docx|html|json|yaml|yml|py|ts|tsx))(?=`|\b)",
    re.IGNORECASE,
)


class RetrievalFilters(BaseModel):
    """Allow-listed pre-retrieval metadata filters applied before vector/BM25 scoring."""

    model_config = ConfigDict(extra="forbid")

    source_type: SourceTypeFilter | None = None
    source_name: str | None = Field(default=None, max_length=255)
    item_id: UUID | None = None
    connector_id: UUID | None = None
    file_ext: str | None = Field(default=None, max_length=16)
    section_heading: str | None = Field(default=None, max_length=200)

    @field_validator("source_name", "section_heading")
    @classmethod
    def _strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        trimmed = value.strip()
        return trimmed or None

    @field_validator("file_ext")
    @classmethod
    def _normalize_ext(cls, value: str | None) -> str | None:
        if value is None:
            return None
        trimmed = value.strip().lower()
        if not trimmed:
            return None
        return trimmed if trimmed.startswith(".") else f".{trimmed}"

    def is_empty(self) -> bool:
        return not any(
            (
                self.source_type,
                self.source_name,
                self.item_id,
                self.connector_id,
                self.file_ext,
                self.section_heading,
            )
        )

    def to_metadata_filter(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if self.source_type is not None:
            payload["source_type"] = self.source_type
        if self.source_name is not None:
            payload["source_name"] = self.source_name
        if self.item_id is not None:
            payload["item_id"] = str(self.item_id)
        if self.connector_id is not None:
            payload["connector_id"] = str(self.connector_id)
        if self.file_ext is not None:
            payload["file_ext"] = self.file_ext
        if self.section_heading is not None:
            payload["section_heading"] = self.section_heading
        return payload


def extract_auto_filters(query: str) -> RetrievalFilters:
    """Heuristically detect explicit filename, file extension, or connector scope in a query.

    Used with an automatic unfiltered fallback in retrieval_node so recall is never harmed.
    """
    text = (query or "").strip()
    if not text:
        return RetrievalFilters()

    lowered = text.lower()
    source_name: str | None = None
    file_ext: str | None = None
    source_type: SourceTypeFilter | None = None

    filename_match = _FILENAME_RE.search(text)
    if filename_match:
        source_name = filename_match.group(1)

    if source_name is None:
        if re.search(r"\b(in|from|inside)\s+(the\s+)?(pdf|pdfs)\b|\bpdf\s+(file|files|doc|docs|document|documents)\b", lowered):
            file_ext = ".pdf"
        elif re.search(r"\b(in|from|inside)\s+(the\s+)?markdown\b|\bmarkdown\s+(file|files|doc|docs)\b", lowered):
            file_ext = ".md"
        elif re.search(r"\b(in|from|inside)\s+(the\s+)?(docx|word\s+doc|word\s+document)\b|\bdocx\s+(file|files)\b", lowered):
            file_ext = ".docx"

    if re.search(r"\b(from|in)\s+notion\b|\bnotion\s+(docs|pages|notes)\b", lowered):
        source_type = "notion"
    elif re.search(r"\b(google\s+drive|gdrive)\b", lowered):
        source_type = "gdrive"
    elif re.search(r"\b(crawled\s+web|web\s+crawler|from\s+web\s+docs)\b", lowered):
        source_type = "web"

    return RetrievalFilters(
        source_type=source_type,
        source_name=source_name,
        file_ext=file_ext,
    )
