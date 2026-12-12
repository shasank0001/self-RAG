from __future__ import annotations

import csv
import importlib
import importlib.util
import io
import json
import logging
import re
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup, Tag

from app.core.config import Settings, get_settings
from app.models.item import ItemSourceType
from app.services.ingestion.errors import ParserExecutionError, ParserUnsupportedTypeError

logger = logging.getLogger(__name__)

_MAX_ZIP_MEMBERS = 512
_MAX_ZIP_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
_MAX_XLSX_COLS = 128
_ZIP_READ_CHUNK_BYTES = 64 * 1024
_XLSX_COL_RE = re.compile(r"^([A-Z]+)")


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


class FallbackParser(BaseParser):
    """Attempt a modern layout-aware parser first and degrade cleanly to built-in parsing on error."""

    def __init__(self, primary: BaseParser, fallback: BaseParser) -> None:
        self._primary = primary
        self._fallback = fallback

    def parse(self, payload: ParsePayload) -> ParsedText:
        try:
            return self._primary.parse(payload)
        except Exception:  # noqa: BLE001
            logger.warning(
                "Primary parser %s failed for %s; falling back to %s",
                type(self._primary).__name__,
                payload.source_name,
                type(self._fallback).__name__,
                exc_info=True,
            )
            return self._fallback.parse(payload)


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
    # Drop completely empty spacer columns that PDF table detectors occasionally emit.
    non_empty_cols = [c for c in range(col_count) if any(row[c] for row in padded)]
    if not non_empty_cols:
        return ""
    padded = [[row[c] for c in non_empty_cols] for row in padded]
    col_count = len(non_empty_cols)
    lines = [
        "| " + " | ".join(padded[0]) + " |",
        "| " + " | ".join("---" for _ in range(col_count)) + " |",
    ]
    for row in padded[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _block_overlaps_bbox(
    block_bbox: tuple[float, float, float, float],
    table_bbox: tuple[float, float, float, float],
    *,
    margin: float = 2.0,
) -> bool:
    bx0, by0, bx1, by1 = block_bbox
    tx0, ty0, tx1, ty1 = table_bbox
    tx0 -= margin
    ty0 -= margin
    tx1 += margin
    ty1 += margin

    inter_x0 = max(bx0, tx0)
    inter_y0 = max(by0, ty0)
    inter_x1 = min(bx1, tx1)
    inter_y1 = min(by1, ty1)
    if inter_x1 <= inter_x0 or inter_y1 <= inter_y0:
        return False

    inter_area = (inter_x1 - inter_x0) * (inter_y1 - inter_y0)
    block_area = max((bx1 - bx0) * (by1 - by0), 1e-6)
    cx = (bx0 + bx1) / 2.0
    cy = (by0 + by1) / 2.0
    center_inside = (tx0 <= cx <= tx1) and (ty0 <= cy <= ty1)
    return center_inside or (inter_area / block_area) >= 0.45


def _ocr_pdf_page(page: Any) -> tuple[str, bool]:
    """Best-effort OCR for a single PyMuPDF page using pytesseract + Pillow when installed."""
    try:
        pytesseract = importlib.import_module("pytesseract")
        pil_image = importlib.import_module("PIL.Image")
    except ImportError:
        return "", False

    pixmap = page.get_pixmap(dpi=200)
    image = pil_image.open(io.BytesIO(pixmap.tobytes("png")))
    text = str(pytesseract.image_to_string(image) or "").strip()
    return text, True


class PdfParser(BaseParser):
    def __init__(self, *, ocr_enabled: bool = False) -> None:
        self._ocr_enabled = ocr_enabled

    def parse(self, payload: ParsePayload) -> ParsedText:
        if payload.file_bytes is None:
            raise ParserExecutionError(message="PDF payload is missing file bytes")

        try:
            import pymupdf
        except ImportError as exc:
            raise ParserExecutionError(message="PyMuPDF is not installed") from exc

        try:
            page_blocks: list[str] = []
            table_count = 0
            ocr_pages = 0
            ocr_backend_missing = False

            with pymupdf.open(stream=payload.file_bytes, filetype="pdf") as document:
                page_count = document.page_count
                for index in range(page_count):
                    page = document.load_page(index)
                    detected_tables: list[tuple[tuple[float, float, float, float], str]] = []
                    if hasattr(page, "find_tables"):
                        try:
                            finder = page.find_tables()
                            for table in getattr(finder, "tables", []) or []:
                                extracted = table.extract() or []
                                md = _format_markdown_table(extracted)
                                raw_bbox = getattr(table, "bbox", None)
                                if md and raw_bbox and len(raw_bbox) == 4:
                                    bbox = (float(raw_bbox[0]), float(raw_bbox[1]), float(raw_bbox[2]), float(raw_bbox[3]))
                                    detected_tables.append((bbox, md))
                                    table_count += 1
                                elif md:
                                    detected_tables.append(((0.0, 1e9, 0.0, 1e9), md))
                                    table_count += 1
                        except Exception:  # noqa: BLE001
                            # Table detection is best-effort; never fail text extraction.
                            pass

                    table_bboxes = [bbox for bbox, _ in detected_tables]
                    ordered_items: list[tuple[float, float, str]] = []

                    blocks_extracted = False
                    if hasattr(page, "get_text"):
                        try:
                            raw_blocks = page.get_text("blocks")
                        except Exception:  # noqa: BLE001
                            logger.debug("PDF block extraction failed on page %s; falling back to plain text", index)
                            raw_blocks = None
                        if isinstance(raw_blocks, list):
                            blocks_extracted = True
                            for block in raw_blocks:
                                if not isinstance(block, (tuple, list)) or len(block) < 5:
                                    continue
                                # block_type 0 == text (ignore image blocks)
                                if len(block) >= 7 and block[6] != 0:
                                    continue
                                text_val = str(block[4] or "").strip()
                                if not text_val:
                                    continue
                                bx0, by0, bx1, by1 = (
                                    float(block[0]),
                                    float(block[1]),
                                    float(block[2]),
                                    float(block[3]),
                                )
                                if table_bboxes and any(
                                    _block_overlaps_bbox((bx0, by0, bx1, by1), tb) for tb in table_bboxes
                                ):
                                    continue
                                ordered_items.append((by0, bx0, text_val))

                    if not blocks_extracted:
                        page_text = (page.get_text("text") or "").strip()
                        if page_text:
                            ordered_items.append((0.0, 0.0, page_text))

                    for bbox, md in detected_tables:
                        ordered_items.append((bbox[1], bbox[0], md))

                    ordered_items.sort(key=lambda entry: (entry[0], entry[1]))
                    parts = [entry[2] for entry in ordered_items if entry[2]]

                    if not parts and self._ocr_enabled:
                        ocr_text, ocr_available = _ocr_pdf_page(page)
                        if not ocr_available:
                            ocr_backend_missing = True
                        elif ocr_text:
                            parts.append(ocr_text)
                            ocr_pages += 1

                    if parts:
                        page_blocks.append(f"## Page {index + 1}\n\n" + "\n\n".join(parts))
        except ParserExecutionError:
            raise
        except Exception as exc:
            raise ParserExecutionError(message="Failed to parse PDF document") from exc

        normalized = normalize_text("\n\n".join(page_blocks))
        if not normalized:
            if not self._ocr_enabled:
                raise ParserExecutionError(
                    message=(
                        "PDF contains no extractable text (appears to be scanned; "
                        "enable PDF_OCR_ENABLED=true with docling or pytesseract to OCR)"
                    )
                )
            if ocr_backend_missing:
                raise ParserExecutionError(
                    message="PDF contains no extractable text and no OCR backend (docling or pytesseract) is installed"
                )
            raise ParserExecutionError(message="PDF contains no extractable text")

        metadata: dict[str, str | int] = {
            "parser": "pymupdf",
            "page_count": page_count,
            "table_count": table_count,
        }
        if ocr_pages:
            metadata["ocr_pages"] = ocr_pages
        return ParsedText(normalized_text=normalized, metadata=metadata)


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


class CsvParser(BaseParser):
    def parse(self, payload: ParsePayload) -> ParsedText:
        raw_text = payload.raw_text
        if raw_text is None and payload.file_bytes is not None:
            try:
                raw_text = payload.file_bytes.decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                raise ParserExecutionError(message="Unable to decode CSV file as UTF-8") from exc
        if raw_text is None:
            raise ParserExecutionError(message="CSV payload is missing content")

        rows = [row for row in csv.reader(io.StringIO(raw_text)) if any(cell.strip() for cell in row)]
        if not rows:
            raise ParserExecutionError(message="CSV file contains no rows")

        header = rows[0]
        body_rows = rows[1:]
        # Group very large CSVs into table blocks of 50 rows repeating the header so every chunk keeps column names.
        chunk_rows = 50
        sections: list[str] = []
        if not body_rows:
            md = _format_markdown_table([header])
            if md:
                sections.append(md)
        else:
            for offset in range(0, len(body_rows), chunk_rows):
                block = [header, *body_rows[offset : offset + chunk_rows]]
                md = _format_markdown_table(block)
                if md:
                    sections.append(md)

        normalized = normalize_text("\n\n".join(sections))
        if not normalized:
            raise ParserExecutionError(message="CSV contains no extractable text")
        return ParsedText(
            normalized_text=normalized,
            metadata={"parser": "csv", "row_count": len(rows)},
        )


class JsonParser(BaseParser):
    def parse(self, payload: ParsePayload) -> ParsedText:
        raw_text = payload.raw_text
        if raw_text is None and payload.file_bytes is not None:
            try:
                raw_text = payload.file_bytes.decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                raise ParserExecutionError(message="Unable to decode JSON file as UTF-8") from exc
        if raw_text is None:
            raise ParserExecutionError(message="JSON payload is missing content")

        try:
            parsed_obj = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ParserExecutionError(message="Invalid JSON document") from exc

        formatted = json.dumps(parsed_obj, indent=2, ensure_ascii=False, sort_keys=False)
        normalized = normalize_text(f"```json\n{formatted}\n```")
        return ParsedText(
            normalized_text=normalized,
            metadata={"parser": "json", "character_count": len(normalized)},
        )


class HtmlParser(BaseParser):
    def parse(self, payload: ParsePayload) -> ParsedText:
        raw_html = payload.raw_text
        if raw_html is None and payload.file_bytes is not None:
            try:
                raw_html = payload.file_bytes.decode("utf-8-sig")
            except UnicodeDecodeError:
                raw_html = payload.file_bytes.decode("latin-1", errors="replace")
        if raw_html is None:
            raise ParserExecutionError(message="HTML payload is missing content")

        soup = BeautifulSoup(raw_html, "html.parser")
        for tag in soup(["script", "style", "noscript", "svg"]):
            tag.decompose()

        parts: list[str] = []
        root = soup.body if soup.body is not None else soup

        def _walk(node: Tag) -> None:
            for child in node.children:
                if not isinstance(child, Tag):
                    continue
                name = child.name.lower()
                if name in {"h1", "h2", "h3", "h4", "h5", "h6"}:
                    level = int(name[1])
                    txt = " ".join(child.get_text(" ", strip=True).split())
                    if txt:
                        parts.append(f"{'#' * level} {txt}")
                elif name == "table":
                    rows: list[list[str]] = []
                    for tr in child.find_all("tr"):
                        cells = [
                            " ".join(td.get_text(" ", strip=True).split())
                            for td in tr.find_all(["th", "td"])
                        ]
                        if any(cells):
                            rows.append(cells)
                    md = _format_markdown_table(rows)
                    if md:
                        parts.append(md)
                elif name == "pre":
                    code_txt = child.get_text("\n").strip()
                    if code_txt:
                        parts.append(f"```\n{code_txt}\n```")
                elif name in {"ul", "ol"}:
                    items = [
                        f"- {' '.join(li.get_text(' ', strip=True).split())}"
                        for li in child.find_all("li", recursive=False)
                        if li.get_text(strip=True)
                    ]
                    if items:
                        parts.append("\n".join(items))
                elif name in {"p", "blockquote"}:
                    txt = " ".join(child.get_text(" ", strip=True).split())
                    if txt:
                        parts.append(txt)
                else:
                    _walk(child)

        _walk(root)
        if not parts:
            fallback = " ".join(root.get_text(" ", strip=True).split())
            if fallback:
                parts.append(fallback)

        normalized = normalize_text("\n\n".join(parts))
        if not normalized:
            raise ParserExecutionError(message="HTML contains no extractable text")
        return ParsedText(
            normalized_text=normalized,
            metadata={"parser": "html", "character_count": len(normalized)},
        )


def _open_safe_zip(file_bytes: bytes, *, format_label: str) -> zipfile.ZipFile:
    try:
        zf = zipfile.ZipFile(io.BytesIO(file_bytes))
    except zipfile.BadZipFile as exc:
        raise ParserExecutionError(message=f"Invalid {format_label} archive") from exc
    infos = zf.infolist()
    if len(infos) > _MAX_ZIP_MEMBERS:
        zf.close()
        raise ParserExecutionError(message=f"{format_label} archive exceeds maximum member count")
    total_size = sum(info.file_size for info in infos)
    if total_size > _MAX_ZIP_UNCOMPRESSED_BYTES:
        zf.close()
        raise ParserExecutionError(message=f"{format_label} archive exceeds uncompressed size limit")
    return zf


def _col_letters_to_index(ref: str) -> int:
    match = _XLSX_COL_RE.match(ref.upper())
    if not match:
        return 0
    acc = 0
    for ch in match.group(1):
        acc = (acc * 26) + (ord(ch) - ord("A") + 1)
    return max(0, acc - 1)


def _read_zip_entry_bounded(
    zf: zipfile.ZipFile,
    member_name: str,
    *,
    budget: list[int],
    format_label: str,
) -> bytes:
    """Stream-read a ZIP entry enforcing a hard decompressed byte budget (defends against forged ZIP headers)."""
    chunks: list[bytes] = []
    with zf.open(member_name, "r") as stream:
        while True:
            piece = stream.read(_ZIP_READ_CHUNK_BYTES)
            if not piece:
                break
            budget[0] -= len(piece)
            if budget[0] < 0:
                raise ParserExecutionError(
                    message=f"{format_label} archive exceeds uncompressed size limit during decompression"
                )
            chunks.append(piece)
    return b"".join(chunks)


def _resolve_xlsx_sheets(
    zf: zipfile.ZipFile,
    names: set[str],
    *,
    budget: list[int],
) -> list[tuple[str, str]]:
    """Resolve ordered (sheet_title, member_path) pairs via workbook.xml + workbook.xml.rels."""
    rels_map: dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in names:
        rels_root = ET.fromstring(
            _read_zip_entry_bounded(zf, "xl/_rels/workbook.xml.rels", budget=budget, format_label="XLSX")
        )
        for rel in rels_root.iter():
            if rel.tag.endswith("}Relationship") or rel.tag == "Relationship":
                rid = rel.attrib.get("Id")
                target = rel.attrib.get("Target")
                if rid and target:
                    normalized_target = target.lstrip("/")
                    if not normalized_target.startswith("xl/"):
                        normalized_target = f"xl/{normalized_target}"
                    rels_map[rid] = normalized_target

    resolved: list[tuple[str, str]] = []
    fallback_titles: list[str] = []
    if "xl/workbook.xml" in names:
        wb_root = ET.fromstring(
            _read_zip_entry_bounded(zf, "xl/workbook.xml", budget=budget, format_label="XLSX")
        )
        for idx, el in enumerate(wb_root.iter(), start=1):
            if not (el.tag.endswith("}sheet") or el.tag == "sheet"):
                continue
            title = el.attrib.get("name") or f"Sheet {idx}"
            fallback_titles.append(title)
            rid = next((val for key, val in el.attrib.items() if key == "id" or key.endswith("}id")), None)
            target_path = rels_map.get(rid or "") if rid else None
            if target_path and target_path in names:
                resolved.append((title, target_path))
    if resolved:
        return resolved

    sheet_files = sorted(
        (n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)),
        key=lambda p: int(re.search(r"sheet(\d+)\.xml$", p).group(1)),  # type: ignore[union-attr]
    )
    return [
        (fallback_titles[idx] if idx < len(fallback_titles) else f"Sheet {idx + 1}", path)
        for idx, path in enumerate(sheet_files)
    ]


class XlsxParser(BaseParser):
    """Zero-dependency OOXML spreadsheet parser extracting sheets as Markdown tables."""

    def parse(self, payload: ParsePayload) -> ParsedText:
        if payload.file_bytes is None:
            raise ParserExecutionError(message="XLSX payload is missing file bytes")

        sections: list[str] = []
        sheet_count = 0
        budget = [_MAX_ZIP_UNCOMPRESSED_BYTES]
        try:
            with _open_safe_zip(payload.file_bytes, format_label="XLSX") as zf:
                names = set(zf.namelist())
                shared_strings: list[str] = []
                if "xl/sharedStrings.xml" in names:
                    ss_root = ET.fromstring(
                        _read_zip_entry_bounded(zf, "xl/sharedStrings.xml", budget=budget, format_label="XLSX")
                    )
                    for si in ss_root.iter():
                        if si.tag.endswith("}si") or si.tag == "si":
                            text_parts = [
                                (el.text or "")
                                for el in si.iter()
                                if el.tag.endswith("}t") or el.tag == "t"
                            ]
                            shared_strings.append("".join(text_parts))

                ordered_sheets = _resolve_xlsx_sheets(zf, names, budget=budget)
                for title, sheet_path in ordered_sheets:
                    sheet_root = ET.fromstring(
                        _read_zip_entry_bounded(zf, sheet_path, budget=budget, format_label="XLSX")
                    )
                    rows: list[list[str]] = []
                    for row_el in sheet_root.iter():
                        if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                            continue
                        row_cells: dict[int, str] = {}
                        fallback_col = 0
                        for cell_el in row_el:
                            if not (cell_el.tag.endswith("}c") or cell_el.tag == "c"):
                                continue
                            ref = cell_el.attrib.get("r", "")
                            col_idx = _col_letters_to_index(ref) if ref else fallback_col
                            fallback_col = col_idx + 1
                            if col_idx >= _MAX_XLSX_COLS:
                                continue
                            cell_type = cell_el.attrib.get("t", "")
                            val = ""
                            if cell_type == "inlineStr":
                                val = "".join(
                                    (t_el.text or "")
                                    for t_el in cell_el.iter()
                                    if t_el.tag.endswith("}t") or t_el.tag == "t"
                                )
                            else:
                                v_el = next(
                                    (c for c in cell_el if c.tag.endswith("}v") or c.tag == "v"),
                                    None,
                                )
                                raw_val = (v_el.text or "").strip() if v_el is not None else ""
                                if cell_type == "s" and raw_val.isdigit():
                                    ss_idx = int(raw_val)
                                    val = shared_strings[ss_idx] if 0 <= ss_idx < len(shared_strings) else ""
                                elif cell_type == "b":
                                    val = "TRUE" if raw_val == "1" else "FALSE"
                                else:
                                    val = raw_val
                            row_cells[col_idx] = val.strip()
                        if row_cells:
                            width = min(_MAX_XLSX_COLS, max(row_cells.keys()) + 1)
                            rows.append([row_cells.get(c, "") for c in range(width)])
                    md = _format_markdown_table(rows)
                    if md:
                        sheet_count += 1
                        sections.append(f"## {title}\n\n{md}")
        except ParserExecutionError:
            raise
        except Exception as exc:
            raise ParserExecutionError(message="Failed to parse XLSX spreadsheet") from exc

        normalized = normalize_text("\n\n".join(sections))
        if not normalized:
            raise ParserExecutionError(message="XLSX contains no extractable text")
        return ParsedText(
            normalized_text=normalized,
            metadata={"parser": "xlsx", "sheet_count": sheet_count},
        )


class PptxParser(BaseParser):
    """Zero-dependency OOXML presentation parser extracting slides, paragraphs, and tables."""

    def parse(self, payload: ParsePayload) -> ParsedText:
        if payload.file_bytes is None:
            raise ParserExecutionError(message="PPTX payload is missing file bytes")

        slides_out: list[str] = []
        slide_count = 0
        budget = [_MAX_ZIP_UNCOMPRESSED_BYTES]
        try:
            with _open_safe_zip(payload.file_bytes, format_label="PPTX") as zf:
                slide_files = sorted(
                    (n for n in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                    key=lambda p: int(re.search(r"slide(\d+)\.xml$", p).group(1)),  # type: ignore[union-attr]
                )
                for idx, slide_path in enumerate(slide_files, start=1):
                    root = ET.fromstring(
                        _read_zip_entry_bounded(zf, slide_path, budget=budget, format_label="PPTX")
                    )
                    parts: list[str] = []
                    # Extract tables first and mark their text elements so we don't duplicate them
                    table_text_ids: set[int] = set()
                    for tbl in root.iter():
                        if not (tbl.tag.endswith("}tbl") or tbl.tag == "tbl"):
                            continue
                        rows: list[list[str]] = []
                        for tr in tbl:
                            if not (tr.tag.endswith("}tr") or tr.tag == "tr"):
                                continue
                            cells: list[str] = []
                            for tc in tr:
                                if not (tc.tag.endswith("}tc") or tc.tag == "tc"):
                                    continue
                                cell_texts: list[str] = []
                                for t_el in tc.iter():
                                    if t_el.tag.endswith("}t") or t_el.tag == "t":
                                        table_text_ids.add(id(t_el))
                                        if t_el.text:
                                            cell_texts.append(t_el.text)
                                cells.append(" ".join("".join(cell_texts).split()))
                            if any(cells):
                                rows.append(cells)
                        md = _format_markdown_table(rows)
                        if md:
                            parts.append(md)

                    # Extract paragraphs outside tables
                    para_parts: list[str] = []
                    for p_el in root.iter():
                        if not (p_el.tag.endswith("}p") or p_el.tag == "p"):
                            continue
                        runs = [
                            t_el.text
                            for t_el in p_el.iter()
                            if (t_el.tag.endswith("}t") or t_el.tag == "t")
                            and id(t_el) not in table_text_ids
                            and t_el.text
                        ]
                        line = " ".join("".join(runs).split())
                        if line:
                            para_parts.append(line)

                    combined = [*para_parts, *parts]
                    if combined:
                        slide_count += 1
                        slides_out.append(f"## Slide {idx}\n\n" + "\n\n".join(combined))
        except ParserExecutionError:
            raise
        except Exception as exc:
            raise ParserExecutionError(message="Failed to parse PPTX presentation") from exc

        normalized = normalize_text("\n\n".join(slides_out))
        if not normalized:
            raise ParserExecutionError(message="PPTX contains no extractable text")
        return ParsedText(
            normalized_text=normalized,
            metadata={"parser": "pptx", "slide_count": slide_count},
        )


def _is_module_available(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


class DoclingParser(BaseParser):
    """Optional layout-aware parser powered by Docling (install extra 'parsing')."""

    def __init__(self, *, ocr_enabled: bool = False) -> None:
        self._ocr_enabled = ocr_enabled

    def _build_converter(self, converter_mod: Any) -> Any:
        converter_cls = converter_mod.DocumentConverter
        try:
            base_models = importlib.import_module("docling.datamodel.base_models")
            pipeline_options_mod = importlib.import_module("docling.datamodel.pipeline_options")
            input_format = getattr(base_models, "InputFormat", None)
            pdf_options_cls = getattr(pipeline_options_mod, "PdfPipelineOptions", None)
            pdf_format_opt_cls = getattr(converter_mod, "PdfFormatOption", None)
            if input_format is not None and pdf_options_cls is not None and pdf_format_opt_cls is not None:
                pdf_opts = pdf_options_cls(do_ocr=self._ocr_enabled)
                return converter_cls(
                    format_options={input_format.PDF: pdf_format_opt_cls(pipeline_options=pdf_opts)}
                )
        except (ImportError, TypeError, AttributeError):
            logger.debug("Docling PdfPipelineOptions unavailable; instantiating default DocumentConverter")
        return converter_cls()

    def parse(self, payload: ParsePayload) -> ParsedText:
        if payload.file_bytes is None:
            raise ParserExecutionError(message="Docling parser requires file bytes")
        try:
            converter_mod = importlib.import_module("docling.document_converter")
        except ImportError as exc:
            raise ParserExecutionError(message="docling is not installed") from exc

        suffix = Path(payload.source_name).suffix.lower() or ".bin"
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tmp:
            tmp.write(payload.file_bytes)
            tmp.flush()
            converter = self._build_converter(converter_mod)
            result = converter.convert(tmp.name)
            document = getattr(result, "document", result)
            markdown = document.export_to_markdown()

        normalized = normalize_text(str(markdown or ""))
        if not normalized:
            raise ParserExecutionError(message="Docling produced empty markdown output")
        return ParsedText(
            normalized_text=normalized,
            metadata={"parser": "docling", "character_count": len(normalized)},
        )


class MarkItDownParser(BaseParser):
    """Optional multi-format parser powered by Microsoft MarkItDown (install extra 'parsing')."""

    def parse(self, payload: ParsePayload) -> ParsedText:
        if payload.file_bytes is None:
            raise ParserExecutionError(message="MarkItDown parser requires file bytes")
        try:
            md_mod = importlib.import_module("markitdown")
            md_cls = md_mod.MarkItDown
        except ImportError as exc:
            raise ParserExecutionError(message="markitdown is not installed") from exc

        suffix = Path(payload.source_name).suffix.lower() or ".bin"
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tmp:
            tmp.write(payload.file_bytes)
            tmp.flush()
            converter = md_cls()
            result = converter.convert(tmp.name)
            text_content = getattr(result, "text_content", str(result))

        normalized = normalize_text(str(text_content or ""))
        if not normalized:
            raise ParserExecutionError(message="MarkItDown produced empty text output")
        return ParsedText(
            normalized_text=normalized,
            metadata={"parser": "markitdown", "character_count": len(normalized)},
        )


_RICH_MEDIA_TYPES = {
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "text/html",
}


class ParserFactory:
    SUPPORTED_UPLOAD_TYPES = {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".csv": "text/csv",
        ".html": "text/html",
        ".htm": "text/html",
        ".json": "application/json",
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

        raise ParserUnsupportedTypeError(
            message="Supported uploads: PDF, DOCX, PPTX, XLSX, CSV, HTML, JSON, MD, and TXT"
        )

    @classmethod
    def _create_builtin_parser(cls, media_type: str, *, ocr_enabled: bool) -> BaseParser:
        if media_type == "application/pdf":
            return PdfParser(ocr_enabled=ocr_enabled)
        if media_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
            return DocxParser()
        if media_type == "application/vnd.openxmlformats-officedocument.presentationml.presentation":
            return PptxParser()
        if media_type == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet":
            return XlsxParser()
        if media_type == "text/csv":
            return CsvParser()
        if media_type == "application/json":
            return JsonParser()
        if media_type == "text/html":
            return HtmlParser()
        if media_type in {"text/plain", "text/markdown"}:
            return RawTextParser()
        raise ParserUnsupportedTypeError(message="Unable to select parser for the uploaded file")

    @classmethod
    def create_parser(cls, payload: ParsePayload, *, settings: Settings | None = None) -> BaseParser:
        if payload.source_type == ItemSourceType.TEXT:
            return RawTextParser()
        if payload.source_type in {
            ItemSourceType.WEB,
            ItemSourceType.NOTION,
            ItemSourceType.GDRIVE,
            ItemSourceType.GITHUB,
            ItemSourceType.LOCAL_FOLDER,
        }:
            if payload.raw_text is not None:
                return RawTextParser()

        resolved_settings = settings or get_settings()
        media_type = cls.resolve_upload_media_type(payload.source_name, payload.media_type)
        builtin = cls._create_builtin_parser(media_type, ocr_enabled=resolved_settings.pdf_ocr_enabled)

        backend = (resolved_settings.document_parser_backend or "auto").strip().lower()
        if backend == "builtin" or media_type not in _RICH_MEDIA_TYPES:
            return builtin

        if backend == "docling":
            if _is_module_available("docling"):
                return FallbackParser(DoclingParser(ocr_enabled=resolved_settings.pdf_ocr_enabled), builtin)
            logger.warning("DOCUMENT_PARSER_BACKEND=docling requested but docling is not installed; using built-in parser")
            return builtin

        if backend == "markitdown":
            if _is_module_available("markitdown"):
                return FallbackParser(MarkItDownParser(), builtin)
            logger.warning(
                "DOCUMENT_PARSER_BACKEND=markitdown requested but markitdown is not installed; using built-in parser"
            )
            return builtin

        # backend == "auto"
        if _is_module_available("docling"):
            return FallbackParser(DoclingParser(ocr_enabled=resolved_settings.pdf_ocr_enabled), builtin)
        if _is_module_available("markitdown"):
            return FallbackParser(MarkItDownParser(), builtin)
        return builtin
