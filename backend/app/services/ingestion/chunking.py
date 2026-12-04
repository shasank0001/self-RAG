from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re
from typing import Mapping
from uuid import UUID

from app.core.config import Settings
from app.models.item import ItemSourceType

VectorMetadataValue = str | int | float | bool

REQUIRED_METADATA_FIELDS = {
    "item_id",
    "bin_id",
    "source_name",
    "source_type",
    "chunk_index",
    "chunk_id",
    "content_hash",
}

_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*#*$")
_FENCE_RE = re.compile(r"^\s*```")
_TABLE_ROW_RE = re.compile(r"^\s*\|.*\|\s*$")


@dataclass(slots=True)
class ChunkRecord:
    chunk_id: str
    chunk_index: int
    text: str
    metadata: dict[str, VectorMetadataValue]
    embedding_text: str = ""


@dataclass(slots=True)
class _StructuralSection:
    heading: str
    heading_path: str
    blocks: list[tuple[str, str]]  # (kind: "prose" | "code" | "table", content)


def _build_chunk_id(*, item_id: UUID, chunk_index: int, chunk_text: str) -> str:
    suffix = sha256(chunk_text.encode("utf-8")).hexdigest()[:12]
    return f"{item_id}:{chunk_index}:{suffix}"


def _normalize_metadata_value(value: object) -> VectorMetadataValue:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value
    if isinstance(value, str):
        return value
    return str(value)


def normalize_chunk_metadata(raw_metadata: Mapping[str, object]) -> dict[str, VectorMetadataValue]:
    return {key: _normalize_metadata_value(value) for key, value in raw_metadata.items()}


def validate_chunk_metadata(metadata: Mapping[str, object]) -> dict[str, VectorMetadataValue]:
    normalized_metadata = normalize_chunk_metadata(metadata)

    missing = REQUIRED_METADATA_FIELDS.difference(normalized_metadata.keys())
    if missing:
        missing_fields = ", ".join(sorted(missing))
        raise ValueError(f"Chunk metadata is missing required keys: {missing_fields}")

    required_string_fields = ["item_id", "bin_id", "source_name", "source_type", "chunk_id", "content_hash"]
    for field_name in required_string_fields:
        value = normalized_metadata.get(field_name)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Chunk metadata field '{field_name}' must be a non-empty string")

    chunk_index = normalized_metadata.get("chunk_index")
    if not isinstance(chunk_index, int) or chunk_index < 0:
        raise ValueError("Chunk metadata field 'chunk_index' must be a non-negative integer")

    return normalized_metadata


def _split_structural_sections(text: str) -> list[_StructuralSection]:
    lines = text.replace("\r\n", "\n").split("\n")
    heading_stack: list[tuple[int, str]] = []
    sections: list[_StructuralSection] = []

    current_heading = ""
    current_path = ""
    current_blocks: list[tuple[str, str]] = []

    def _flush_section() -> None:
        nonlocal current_blocks
        if current_blocks:
            sections.append(
                _StructuralSection(
                    heading=current_heading,
                    heading_path=current_path,
                    blocks=current_blocks,
                )
            )
            current_blocks = []

    idx = 0
    total = len(lines)
    while idx < total:
        line = lines[idx]

        # Atomic fenced code block
        if _FENCE_RE.match(line):
            code_lines = [line]
            idx += 1
            while idx < total:
                code_lines.append(lines[idx])
                if _FENCE_RE.match(lines[idx]):
                    idx += 1
                    break
                idx += 1
            current_blocks.append(("code", "\n".join(code_lines).strip()))
            continue

        # Markdown heading boundary
        heading_match = _HEADING_RE.match(line)
        if heading_match:
            _flush_section()
            level = len(heading_match.group(1))
            title = heading_match.group(2).strip()
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, title))
            current_heading = title
            current_path = " > ".join(item[1] for item in heading_stack)
            idx += 1
            continue

        # Atomic Markdown table block
        if _TABLE_ROW_RE.match(line):
            table_lines = [line]
            idx += 1
            while idx < total and _TABLE_ROW_RE.match(lines[idx]):
                table_lines.append(lines[idx])
                idx += 1
            current_blocks.append(("table", "\n".join(table_lines).strip()))
            continue

        if not line.strip():
            idx += 1
            continue

        # Prose paragraph
        para_lines = [line]
        idx += 1
        while (
            idx < total
            and lines[idx].strip()
            and not _FENCE_RE.match(lines[idx])
            and not _HEADING_RE.match(lines[idx])
            and not _TABLE_ROW_RE.match(lines[idx])
        ):
            para_lines.append(lines[idx])
            idx += 1
        current_blocks.append(("prose", "\n".join(para_lines).strip()))

    _flush_section()
    return sections


def _pack_section_chunks(
    section: _StructuralSection,
    *,
    chunk_size: int,
    chunk_overlap: int,
    splitter,
) -> list[tuple[str, bool, bool]]:
    """Pack atomic blocks into chunks up to chunk_size without splitting code blocks or tables."""
    packed: list[tuple[str, bool, bool]] = []
    buffer_parts: list[str] = []
    buffer_len = 0
    has_code = False
    has_table = False

    def _flush_buffer() -> None:
        nonlocal buffer_parts, buffer_len, has_code, has_table
        if buffer_parts:
            packed.append(("\n\n".join(buffer_parts), has_code, has_table))
            buffer_parts = []
            buffer_len = 0
            has_code = False
            has_table = False

    max_atomic_chars = max(chunk_size * 4, 12000)

    for kind, content in section.blocks:
        if not content:
            continue
        # Recursively split oversized prose; keep normal code/tables atomic, but still cap
        # pathological multi-kilobyte blocks so they never exceed embedding token limits.
        if kind == "prose" and len(content) > chunk_size:
            pieces = splitter.split_text(content)
        elif kind in {"code", "table"} and len(content) > max_atomic_chars:
            pieces = splitter.split_text(content)
        else:
            pieces = [content]
        for piece in pieces:
            piece = piece.strip()
            if not piece:
                continue
            additional = len(piece) + (2 if buffer_parts else 0)
            if buffer_parts and (buffer_len + additional) > chunk_size:
                _flush_buffer()
                if chunk_overlap > 0 and kind == "prose" and packed:
                    prev_text = packed[-1][0]
                    tail = prev_text[-chunk_overlap:].strip()
                    if tail and (len(tail) + len(piece) + 2) <= chunk_size:
                        buffer_parts = [tail]
                        buffer_len = len(tail)
            buffer_parts.append(piece)
            buffer_len += len(piece) + (2 if len(buffer_parts) > 1 else 0)
            if kind == "code":
                has_code = True
            elif kind == "table":
                has_table = True

    _flush_buffer()
    return packed


def build_contextual_embedding_text(
    *,
    source_name: str,
    section_path: str,
    chunk_text: str,
) -> str:
    header_parts = [f"Source: {source_name}"]
    if section_path:
        header_parts.append(f"Section: {section_path}")
    return f"[{' | '.join(header_parts)}]\n{chunk_text}"


def build_chunks(
    *,
    text: str,
    item_id: UUID,
    bin_id: UUID,
    source_name: str,
    source_type: ItemSourceType,
    content_hash: str,
    settings: Settings,
    parser_metadata: dict[str, str | int] | None = None,
    version_number: int | None = None,
    extra_metadata: Mapping[str, object] | None = None,
) -> list[ChunkRecord]:
    try:
        from langchain_text_splitters import RecursiveCharacterTextSplitter
    except ImportError as exc:  # pragma: no cover - dependency validation path
        raise RuntimeError("langchain-text-splitters is required for chunking") from exc

    chunk_size = max(1, settings.chunk_size)
    chunk_overlap = max(0, min(settings.chunk_overlap, chunk_size // 2))
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
    )

    sections = _split_structural_sections(text)
    file_ext = Path(source_name).suffix.lower()

    records: list[ChunkRecord] = []
    chunk_index = 0
    for section in sections:
        packed_chunks = _pack_section_chunks(
            section,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            splitter=splitter,
        )
        for chunk_text, has_code, has_table in packed_chunks:
            chunk_id = _build_chunk_id(item_id=item_id, chunk_index=chunk_index, chunk_text=chunk_text)
            embedding_text = build_contextual_embedding_text(
                source_name=source_name,
                section_path=section.heading_path,
                chunk_text=chunk_text,
            )
            raw_metadata: dict[str, object] = {
                "item_id": str(item_id),
                "bin_id": str(bin_id),
                "source_name": source_name,
                "source_type": source_type.value,
                "chunk_index": chunk_index,
                "chunk_id": chunk_id,
                "content_hash": content_hash,
                "chunk_text": chunk_text,
                "has_code": has_code,
                "has_table": has_table,
            }
            if file_ext:
                raw_metadata["file_ext"] = file_ext
            if section.heading:
                raw_metadata["section_heading"] = section.heading
            if section.heading_path:
                raw_metadata["section_path"] = section.heading_path
            if version_number is not None:
                raw_metadata["version"] = version_number
            if parser_metadata:
                for key, value in parser_metadata.items():
                    metadata_key = "parser_name" if key == "parser" else f"parser_{key}"
                    raw_metadata[metadata_key] = value
            if extra_metadata:
                for extra_key, extra_value in extra_metadata.items():
                    if extra_value is not None:
                        raw_metadata[extra_key] = extra_value

            normalized_metadata = validate_chunk_metadata(raw_metadata)
            records.append(
                ChunkRecord(
                    chunk_id=chunk_id,
                    chunk_index=chunk_index,
                    text=chunk_text,
                    metadata=normalized_metadata,
                    embedding_text=embedding_text,
                )
            )
            chunk_index += 1

    return records
