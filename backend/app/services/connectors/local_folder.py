from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from hashlib import sha256
import json
import logging
import mimetypes
from pathlib import Path
from typing import Any

from app.models.item import ItemSourceType
from app.services.connectors.base import ConnectorError, ExternalDocument, FetchResult

logger = logging.getLogger(__name__)

DEFAULT_LOCAL_EXTENSIONS: tuple[str, ...] = (
    ".md",
    ".mdx",
    ".txt",
    ".rst",
    ".pdf",
    ".docx",
    ".csv",
    ".json",
    ".html",
    ".htm",
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".yaml",
    ".yml",
)
_BINARY_EXTENSIONS: frozenset[str] = frozenset({".pdf", ".docx", ".pptx", ".xlsx"})
DEFAULT_MAX_FILES = 200
MAX_FILES_CAP = 500
DEFAULT_MAX_FILE_BYTES = 5 * 1024 * 1024  # 5 MB


def parse_allowed_local_roots(raw_roots: str) -> list[Path]:
    roots: list[Path] = []
    for part in (raw_roots or "").split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        p = Path(cleaned)
        if not p.is_absolute():
            p = (Path.cwd() / p).resolve()
        else:
            p = p.resolve()
        if p.exists() and p.is_dir():
            roots.append(p)
    return roots


def resolve_and_validate_local_folder(folder_path: str, *, allowed_roots: list[Path]) -> tuple[Path, Path]:
    """Fail-closed validation ensuring folder_path lives inside an explicitly allowlisted root."""
    if not allowed_roots:
        raise ConnectorError(
            "Local folder sync is disabled because LOCAL_FOLDER_CONNECTOR_ROOTS is not configured."
        )
    raw = (folder_path or "").strip()
    if not raw:
        raise ConnectorError("Local folder connector requires a 'path' in config.")
    candidate = Path(raw)
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise ConnectorError(f"Local folder path does not exist or is inaccessible: {raw}") from exc

    if not resolved.is_dir():
        raise ConnectorError(f"Local folder path is not a directory: {raw}")

    for root in allowed_roots:
        if resolved.is_relative_to(root):
            return resolved, root

    raise ConnectorError(
        "Configured local folder path is outside LOCAL_FOLDER_CONNECTOR_ROOTS allowlist."
    )


class LocalFolderConnector:
    """Syncs documents from an explicitly allowlisted server directory with symlink-escape protection."""

    def __init__(
        self,
        *,
        config: dict[str, Any],
        allowed_roots_csv: str,
    ) -> None:
        self._raw_path = str(config.get("path") or "").strip()
        self._allowed_roots = parse_allowed_local_roots(allowed_roots_csv)
        self._recursive = bool(config.get("recursive", True))

        raw_exts = config.get("include_extensions")
        if isinstance(raw_exts, list) and raw_exts:
            self._extensions = tuple(
                ext.lower() if ext.startswith(".") else f".{ext.lower()}"
                for ext in (str(x).strip() for x in raw_exts)
                if ext
            )
        else:
            self._extensions = DEFAULT_LOCAL_EXTENSIONS

        self._max_files = max(1, min(int(config.get("max_files") or DEFAULT_MAX_FILES), MAX_FILES_CAP))
        self._max_file_bytes = max(
            1024,
            min(int(config.get("max_file_bytes") or DEFAULT_MAX_FILE_BYTES), 15 * 1024 * 1024),
        )

    async def validate_credentials(self) -> None:
        await asyncio.to_thread(
            resolve_and_validate_local_folder,
            self._raw_path,
            allowed_roots=self._allowed_roots,
        )

    @staticmethod
    def _parse_cursor(cursor: str | None) -> dict[str, dict[str, Any]]:
        if not cursor:
            return {}
        try:
            payload = json.loads(cursor)
            files = payload.get("files") if isinstance(payload, dict) else None
            if isinstance(files, dict):
                return {str(k): v for k, v in files.items() if isinstance(v, dict)}
        except ValueError:
            logger.debug("Ignoring malformed local folder connector cursor; triggering fresh scan")
        return {}

    def _scan_sync(self, cursor: str | None) -> FetchResult:
        base_dir, allowed_root = resolve_and_validate_local_folder(
            self._raw_path,
            allowed_roots=self._allowed_roots,
        )
        prev_files = self._parse_cursor(cursor)

        iterator = base_dir.rglob("*") if self._recursive else base_dir.glob("*")
        current_files: dict[str, dict[str, Any]] = {}
        documents: list[ExternalDocument] = []
        hit_max_files = False

        for entry in sorted(iterator):
            if entry.is_dir():
                continue

            # Resolve symlinks strictly and verify containment inside the allowlisted root AND base_dir
            try:
                real_file = entry.resolve(strict=True)
            except OSError:
                continue
            if not real_file.is_file():
                continue
            if not real_file.is_relative_to(allowed_root) or not real_file.is_relative_to(base_dir):
                # Silently skip symlink escapes rather than leaking anything outside root
                continue

            ext = real_file.suffix.lower()
            if ext not in self._extensions:
                continue

            try:
                stat = real_file.stat()
            except OSError:
                continue
            if stat.st_size == 0 or stat.st_size > self._max_file_bytes:
                continue

            if len(current_files) >= self._max_files:
                hit_max_files = True
                break

            rel_key = entry.relative_to(base_dir).as_posix()
            mtime_ns = int(stat.st_mtime_ns)
            prev_meta = prev_files.get(rel_key)
            if prev_meta and prev_meta.get("mtime_ns") == mtime_ns and prev_meta.get("sha256"):
                current_files[rel_key] = prev_meta
                continue

            raw_bytes = real_file.read_bytes()
            digest = sha256(raw_bytes).hexdigest()
            current_files[rel_key] = {"mtime_ns": mtime_ns, "sha256": digest}

            if prev_meta and prev_meta.get("sha256") == digest:
                continue

            updated_at = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
            media_type = mimetypes.guess_type(real_file.name)[0] or (
                "text/markdown" if ext in {".md", ".mdx"} else "application/octet-stream"
            )
            external_id = f"local:{rel_key}"

            if ext in _BINARY_EXTENSIONS:
                documents.append(
                    ExternalDocument(
                        external_id=external_id,
                        source_name=rel_key,
                        source_type=ItemSourceType.LOCAL_FOLDER,
                        file_bytes=raw_bytes,
                        media_type=media_type,
                        source_updated_at=updated_at,
                        content_hash=digest,
                    )
                )
            else:
                try:
                    text_content = raw_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                if not text_content.strip():
                    continue
                documents.append(
                    ExternalDocument(
                        external_id=external_id,
                        source_name=rel_key,
                        source_type=ItemSourceType.LOCAL_FOLDER,
                        raw_text=text_content,
                        media_type=media_type,
                        source_updated_at=updated_at,
                        content_hash=digest,
                    )
                )

        if hit_max_files:
            deleted_external_ids = []
            merged_files = {**prev_files, **current_files}
        else:
            deleted_external_ids = [
                f"local:{old_rel}"
                for old_rel in sorted(prev_files.keys())
                if old_rel not in current_files
            ]
            merged_files = current_files
        next_cursor = json.dumps({"files": merged_files}, separators=(",", ":"), sort_keys=True)
        return FetchResult(
            documents=documents,
            deleted_external_ids=deleted_external_ids,
            next_cursor=next_cursor,
        )

    async def fetch_changes(self, cursor: str | None = None) -> FetchResult:
        return await asyncio.to_thread(self._scan_sync, cursor)
