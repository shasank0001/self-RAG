from __future__ import annotations

import io
import re
from dataclasses import dataclass
from pathlib import Path

from app.models.item import ItemSourceType
from app.services.ingestion.errors import ParserExecutionError, ParserUnsupportedTypeError


def normalize_text(value: str) -> str:
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    in_fence = False
    cleaned_lines: list[str] = []
    for line in normalized.split("\n"):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            cleaned_lines.append(stripped)
        elif in_fence:
            cleaned_lines.append(line.rstrip())
        else:
            cleaned_lines.append(stripped)
    normalized = "\n".join(cleaned_lines)
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    return normalized.strip()


@dataclass(slots=True)
class ParsePayload:
    source_name: str
    source_type: ItemSourceType
    media_type: str | None
    raw_text: str | None
    file_bytes: bytes | None


@dataclass(slots=True)
class ParsedText:
    normalized_text: str
    metadata: dict[str, str | int]


class BaseParser:
    def parse(self, payload: ParsePayload) -> ParsedText:
        raise NotImplementedError


class RawTextParser(BaseParser):
    def parse(self, payload: ParsePayload) -> ParsedText:
        raw_text = payload.raw_text
        if raw_text is None and payload.file_bytes is not None:
            try:
                raw_text = payload.file_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ParserExecutionError(message="Unable to decode text file as UTF-8") from exc

        if raw_text is None:
            raise ParserExecutionError(message="No text payload was supplied")

        normalized = normalize_text(raw_text)
        if not normalized:
            raise ParserExecutionError(message="Input text is empty after normalization")

        return ParsedText(
            normalized_text=normalized,
            metadata={
                "parser": "raw_text",
                "character_count": len(normalized),
            },
        )


def _format_markdown_table(rows: list[list[str]]) -> str:
    cleaned_rows = [
        [" ".join((cell or "").split()).replace("|", "\\|") for cell in row]
        for row in rows
        if any((cell or "").strip() for cell in row)
    ]
    if not cleaned_rows:
        return ""
    col_count = max(len(r) for r in cleaned_rows)
    padded = [r + [""] * (col_count - len(r)) for r in cleaned_rows]
    lines = [
        "| " + " | ".join(padded[0]) + " |",
        "| " + " | ".join("---" for _ in range(col_count)) + " |",
    ]
    for row in padded[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


class PdfParser(BaseParser):
    def parse(self, payload: ParsePayload) -> ParsedText:
        if payload.file_bytes is None:
            raise ParserExecutionError(message="PDF payload is missing file bytes")

        try:
            import fitz
        except ImportError as exc:
            raise ParserExecutionError(message="PyMuPDF is not installed") from exc

        try:
            page_blocks: list[str] = []
            table_count = 0
            with fitz.open(stream=payload.file_bytes, filetype="pdf") as document:
                page_count = document.page_count
                for index in range(page_count):
                    page = document.load_page(index)
                    page_text = (page.get_text("text") or "").strip()
                    table_md_parts: list[str] = []
                    if hasattr(page, "find_tables"):
                        try:
                            finder = page.find_tables()
                            for table in getattr(finder, "tables", []) or []:
                                extracted = table.extract() or []
                                md = _format_markdown_table(extracted)
                                if md:
                                    table_md_parts.append(md)
                                    table_count += 1
                        except Exception:
                            # Table detection is best-effort; never fail text extraction.
                            pass
                    parts = [p for p in (page_text, *table_md_parts) if p]
                    if parts:
                        page_blocks.append(f"## Page {index + 1}\n\n" + "\n\n".join(parts))
        except Exception as exc:
            raise ParserExecutionError(message="Failed to parse PDF document") from exc

        normalized = normalize_text("\n\n".join(page_blocks))
        if not normalized:
            raise ParserExecutionError(message="PDF contains no extractable text")

        return ParsedText(
            normalized_text=normalized,
            metadata={
                "parser": "pymupdf",
                "page_count": page_count,
                "table_count": table_count,
            },
        )


class DocxParser(BaseParser):
    def parse(self, payload: ParsePayload) -> ParsedText:
        if payload.file_bytes is None:
            raise ParserExecutionError(message="DOCX payload is missing file bytes")

        try:
            from docx import Document
            from docx.table import Table
            from docx.text.paragraph import Paragraph
        except ImportError as exc:
            raise ParserExecutionError(message="python-docx is not installed") from exc

        try:
            doc = Document(io.BytesIO(payload.file_bytes))
            text_parts: list[str] = []
            paragraph_count = 0
            table_count = 0
            body = doc.element.body
            if body is not None:
                for child in body.iterchildren():
                    tag = child.tag.rsplit("}", 1)[-1]
                    if tag == "p":
                        paragraph = Paragraph(child, doc)
                        text = paragraph.text.strip()
                        if not text:
                            continue
                        paragraph_count += 1
                        style_name = (paragraph.style.name if paragraph.style else "") or ""
                        if style_name.startswith("Heading "):
                            suffix = style_name.removeprefix("Heading ").strip()
                            level = int(suffix) if suffix.isdigit() else 2
                            level = max(1, min(level, 6))
                            text_parts.append(f"{'#' * level} {text}")
                        elif style_name == "Title":
                            text_parts.append(f"# {text}")
                        else:
                            text_parts.append(text)
                    elif tag == "tbl":
                        table = Table(child, doc)
                        rows = [[cell.text.strip() for cell in row.cells] for row in table.rows]
                        md = _format_markdown_table(rows)
                        if md:
                            table_count += 1
                            text_parts.append(md)
            else:
                for paragraph in doc.paragraphs:
                    if paragraph.text.strip():
                        paragraph_count += 1
                        text_parts.append(paragraph.text.strip())
        except Exception as exc:
            raise ParserExecutionError(message="Failed to parse DOCX document") from exc

        normalized = normalize_text("\n\n".join(text_parts))
        if not normalized:
            raise ParserExecutionError(message="DOCX contains no extractable text")

        return ParsedText(
            normalized_text=normalized,
            metadata={
                "parser": "python-docx",
                "paragraph_count": paragraph_count,
                "table_count": table_count,
            },
        )


class ParserFactory:
    SUPPORTED_UPLOAD_TYPES = {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".txt": "text/plain",
        ".md": "text/markdown",
        ".markdown": "text/markdown",
    }

    @classmethod
    def resolve_upload_media_type(cls, source_name: str, media_type: str | None) -> str:
        suffix = Path(source_name).suffix.lower()
        if suffix in cls.SUPPORTED_UPLOAD_TYPES:
            return cls.SUPPORTED_UPLOAD_TYPES[suffix]

        if media_type is not None and media_type in cls.SUPPORTED_UPLOAD_TYPES.values():
            return media_type

        raise ParserUnsupportedTypeError(message="Only PDF, DOCX, MD, and TXT uploads are supported")

    @classmethod
    def create_parser(cls, payload: ParsePayload) -> BaseParser:
        if payload.source_type == ItemSourceType.TEXT:
            return RawTextParser()
        if payload.source_type in {ItemSourceType.WEB, ItemSourceType.NOTION, ItemSourceType.GDRIVE}:
            if payload.raw_text is not None:
                return RawTextParser()

        media_type = cls.resolve_upload_media_type(payload.source_name, payload.media_type)
        if media_type == "application/pdf":
            return PdfParser()
        if media_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
            return DocxParser()
        if media_type in {"text/plain", "text/markdown"}:
            return RawTextParser()

        raise ParserUnsupportedTypeError(message="Unable to select parser for the uploaded file")
