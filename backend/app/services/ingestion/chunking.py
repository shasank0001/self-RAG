from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
import logging
from pathlib import Path
import re
from typing import Any, Mapping
from uuid import UUID

from app.core.config import Settings
from app.models.item import ItemSourceType

logger = logging.getLogger(__name__)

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
_TOKEN_APPROX_RE = re.compile(r"[A-Za-z0-9_]+|[^\s\w]")


@lru_cache(maxsize=1)
def _load_tiktoken_encoder() -> Any | None:
    try:
        import tiktoken

        return tiktoken.get_encoding("cl100k_base")
    except Exception:  # noqa: BLE001
        logger.debug("tiktoken unavailable; using lightweight token estimator")
        return None


def estimate_tokens(text: str) -> int:
    """Fast deterministic token count using tiktoken if available, else a BPE-approx counter."""
    if not text or not text.strip():
        return 0
    encoder = _load_tiktoken_encoder()
    if encoder is not None:
        try:
            return len(encoder.encode(text, disallowed_special=()))
        except Exception:  # noqa: BLE001
            logger.debug("tiktoken encode failed; falling back to approximate token estimator")
    tokens = _TOKEN_APPROX_RE.findall(text)
    if not tokens:
        return 0
    return sum(max(1, (len(tok) + 3) // 4) if len(tok) > 5 else 1 for tok in tokens)


def _tail_by_tokens(text: str, max_tokens: int) -> str:
    """Return a clean word-boundary suffix of `text` within `max_tokens`."""
    if max_tokens <= 0 or not text.strip():
        return ""
    words = text.split()
    if not words:
        return ""
    selected: list[str] = []
    running_tokens = 0
    for word in reversed(words):
        word_tokens = max(1, estimate_tokens(word))
        if selected and running_tokens + word_tokens > max_tokens:
            break
        selected.append(word)
        running_tokens += word_tokens
    selected.reverse()
    return " ".join(selected).strip()


@dataclass(slots=True)
class ChunkRecord:
    chunk_id: str
    chunk_index: int
    text: str
    metadata: dict[str, VectorMetadataValue]
    embedding_text: str = ""
    parent_chunk_id: str | None = None
    parent_text: str | None = None
    token_count: int = 0
    context_prefix: str | None = None


@dataclass(slots=True)
class _StructuralSection:
    heading: str
    heading_path: str
    blocks: list[tuple[str, str]]  # (kind: "prose" | "code" | "table", content)


def _build_chunk_id(*, item_id: UUID, chunk_index: int, chunk_text: str) -> str:
    suffix = sha256(chunk_text.encode("utf-8")).hexdigest()[:12]
    return f"{item_id}:{chunk_index}:{suffix}"


def _build_parent_chunk_id(*, item_id: UUID, parent_index: int, parent_text: str) -> str:
    suffix = sha256(parent_text.encode("utf-8")).hexdigest()[:12]
    return f"{item_id}:p{parent_index}:{suffix}"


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


@dataclass(slots=True)
class _PackedChild:
    chunk_text: str
    core_text: str
    has_code: bool
    has_table: bool
    token_count: int


def _pack_section_chunks(
    section: _StructuralSection,
    *,
    child_tokens: int,
    overlap_tokens: int,
    max_chunk_chars: int,
    splitter: Any,
) -> list[_PackedChild]:
    """Pack atomic blocks into token-bounded child chunks without splitting normal code blocks or tables."""
    packed: list[_PackedChild] = []
    buffer_parts: list[str] = []
    core_parts: list[str] = []
    buffer_tokens = 0
    buffer_chars = 0
    has_code = False
    has_table = False

    def _flush_buffer() -> None:
        nonlocal buffer_parts, core_parts, buffer_tokens, buffer_chars, has_code, has_table
        if buffer_parts:
            joined = "\n\n".join(buffer_parts)
            core_joined = "\n\n".join(core_parts) if core_parts else joined
            packed.append(
                _PackedChild(
                    chunk_text=joined,
                    core_text=core_joined,
                    has_code=has_code,
                    has_table=has_table,
                    token_count=estimate_tokens(joined),
                )
            )
            buffer_parts = []
            core_parts = []
            buffer_tokens = 0
            buffer_chars = 0
            has_code = False
            has_table = False

    max_atomic_tokens = max(child_tokens * 3, 900)
    max_atomic_chars = max(max_chunk_chars * 4, 12000)

    for kind, content in section.blocks:
        if not content:
            continue
        content_tokens = estimate_tokens(content)
        # Recursively split oversized prose; keep normal code/tables atomic, while still capping
        # pathological multi-kilobyte blocks so they never exceed embedding token limits.
        if kind == "prose" and (content_tokens > child_tokens or len(content) > max_chunk_chars):
            pieces = splitter.split_text(content)
        elif kind in {"code", "table"} and (content_tokens > max_atomic_tokens or len(content) > max_atomic_chars):
            pieces = splitter.split_text(content)
        else:
            pieces = [content]
        for piece in pieces:
            piece = piece.strip()
            if not piece:
                continue
            piece_tokens = max(1, estimate_tokens(piece))
            additional_chars = len(piece) + (2 if buffer_parts else 0)
            exceeds_tokens = (buffer_tokens + piece_tokens) > child_tokens
            exceeds_chars = (buffer_chars + additional_chars) > max_chunk_chars
            if buffer_parts and (exceeds_tokens or exceeds_chars):
                _flush_buffer()
                if overlap_tokens > 0 and kind == "prose" and packed:
                    prev_text = packed[-1].chunk_text
                    tail = _tail_by_tokens(prev_text, overlap_tokens)
                    tail_tokens = estimate_tokens(tail)
                    if (
                        tail
                        and (tail_tokens + piece_tokens) <= child_tokens
                        and (len(tail) + len(piece) + 2) <= max_chunk_chars
                    ):
                        buffer_parts = [tail]
                        buffer_tokens = tail_tokens
                        buffer_chars = len(tail)
            buffer_parts.append(piece)
            core_parts.append(piece)
            buffer_tokens += piece_tokens
            buffer_chars += len(piece) + (2 if len(buffer_parts) > 1 else 0)
            if kind == "code":
                has_code = True
            elif kind == "table":
                has_table = True

    _flush_buffer()
    return packed


def _group_children_into_parents(
    packed_chunks: list[_PackedChild],
    *,
    parent_tokens: int,
) -> list[list[_PackedChild]]:
    """Group contiguous child chunks within a section into parent windows up to `parent_tokens`."""
    if not packed_chunks:
        return []
    groups: list[list[_PackedChild]] = []
    current_group: list[_PackedChild] = []
    current_tokens = 0

    for item in packed_chunks:
        item_tokens = max(1, item.token_count)
        if current_group and (current_tokens + item_tokens) > parent_tokens:
            groups.append(current_group)
            current_group = [item]
            current_tokens = item_tokens
        else:
            current_group.append(item)
            current_tokens += item_tokens

    if current_group:
        groups.append(current_group)
    return groups


def build_contextual_embedding_text(
    *,
    source_name: str,
    section_path: str,
    chunk_text: str,
    context_prefix: str | None = None,
) -> str:
    header_parts = [f"Source: {source_name}"]
    if section_path:
        header_parts.append(f"Section: {section_path}")
    header = f"[{' | '.join(header_parts)}]"
    cleaned_prefix = (context_prefix or "").strip()
    if cleaned_prefix:
        return f"{header}\n{cleaned_prefix}\n\n{chunk_text}"
    return f"{header}\n{chunk_text}"


def _resolve_token_budgets(settings: Settings) -> tuple[int, int, int, int]:
    """Resolve (child_tokens, overlap_tokens, parent_tokens, max_child_chars) while honoring legacy CHUNK_SIZE."""
    fields_set = settings.model_fields_set
    chunk_size_chars = max(64, settings.chunk_size)

    if "chunk_size" in fields_set and "child_chunk_tokens" not in fields_set:
        child_tokens = max(32, round(chunk_size_chars / 3.5))
        max_child_chars = max(chunk_size_chars, child_tokens * 5)
    else:
        child_tokens = max(32, settings.child_chunk_tokens)
        max_child_chars = max(chunk_size_chars, child_tokens * 5, 1400)

    if "chunk_overlap" in fields_set and "child_chunk_overlap_tokens" not in fields_set:
        overlap_tokens = max(0, min(child_tokens // 2, round(settings.chunk_overlap / 3.5)))
    else:
        overlap_tokens = max(0, min(child_tokens // 2, settings.child_chunk_overlap_tokens))

    parent_tokens = max(child_tokens, settings.parent_chunk_tokens)
    return child_tokens, overlap_tokens, parent_tokens, max_child_chars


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

    child_tokens, overlap_tokens, parent_tokens, max_child_chars = _resolve_token_budgets(settings)
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=child_tokens,
        chunk_overlap=overlap_tokens,
        length_function=estimate_tokens,
    )

    sections = _split_structural_sections(text)
    file_ext = Path(source_name).suffix.lower()

    records: list[ChunkRecord] = []
    chunk_index = 0
    parent_index = 0

    for section in sections:
        packed_chunks = _pack_section_chunks(
            section,
            child_tokens=child_tokens,
            overlap_tokens=overlap_tokens,
            max_chunk_chars=max_child_chars,
            splitter=splitter,
        )
        parent_groups = _group_children_into_parents(packed_chunks, parent_tokens=parent_tokens)

        for group in parent_groups:
            parent_text = "\n\n".join(child.core_text for child in group if child.core_text)
            parent_chunk_id = _build_parent_chunk_id(
                item_id=item_id,
                parent_index=parent_index,
                parent_text=parent_text,
            )
            parent_index += 1

            for child in group:
                chunk_text = child.chunk_text
                has_code = child.has_code
                has_table = child.has_table
                token_count = child.token_count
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
                    "parent_chunk_id": parent_chunk_id,
                    "token_count": token_count,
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
                        parent_chunk_id=parent_chunk_id,
                        parent_text=parent_text,
                        token_count=token_count,
                    )
                )
                chunk_index += 1

    return records
