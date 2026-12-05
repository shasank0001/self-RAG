from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
import logging
from typing import Any

import httpx

from app.core.config import get_settings
from app.core.http_client import ResponseSizeLimitExceeded, managed_http_client, read_bounded_response
from app.models.item import ItemSourceType
from app.services.connectors.base import ConnectorError, ExternalDocument, FetchResult

logger = logging.getLogger(__name__)

GDRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024

_GOOGLE_EXPORT_TYPES: dict[str, tuple[str, str, str]] = {
    "application/vnd.google-apps.document": ("text/markdown", "text/markdown", ".md"),
    "application/vnd.google-apps.spreadsheet": ("text/csv", "text/plain", ".txt"),
    "application/vnd.google-apps.presentation": ("text/plain", "text/plain", ".txt"),
}
_SUPPORTED_DOWNLOAD_MIMES: dict[str, str] = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "text/plain": ".txt",
    "text/markdown": ".md",
}


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


class GoogleDriveConnector:
    """Google Drive v3 connector using Drive Changes API for incremental delta sync and deletions."""

    def __init__(self, *, config: dict[str, Any], credentials: dict[str, Any]) -> None:
        self._config = config
        self._credentials = dict(credentials)
        self._access_token = str(credentials.get("access_token") or credentials.get("token") or "").strip()
        self._credentials_updated = False

    async def _refresh_access_token(self, client: httpx.AsyncClient) -> str:
        settings = get_settings()
        refresh_token = str(self._credentials.get("refresh_token") or "").strip()
        client_id = str(self._credentials.get("client_id") or settings.google_oauth_client_id or "").strip()
        client_secret = str(self._credentials.get("client_secret") or settings.google_oauth_client_secret or "").strip()
        if not (refresh_token and client_id and client_secret):
            raise ConnectorError(
                "Google Drive access token expired and OAuth client/refresh credentials are missing.",
                retriable=False,
                status_code=401,
            )
        response = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
                "client_secret": client_secret,
            },
        )
        if response.status_code >= 400:
            raise ConnectorError("Failed to refresh Google Drive OAuth token.", retriable=False, status_code=401)
        data = response.json()
        new_token = str(data.get("access_token") or "").strip()
        if not new_token:
            raise ConnectorError("Google OAuth refresh response missing access_token.")
        self._access_token = new_token
        self._credentials["access_token"] = new_token
        self._credentials_updated = True
        return new_token

    async def _request(
        self,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        max_bytes: int | None = None,
    ) -> httpx.Response:
        if not self._access_token:
            await self._refresh_access_token(client)
        url = f"{GDRIVE_API_BASE}{path}"
        for attempt in range(2):
            try:
                if max_bytes is not None:
                    response = await read_bounded_response(
                        client,
                        method,
                        url,
                        max_bytes=max_bytes,
                        headers={"Authorization": f"Bearer {self._access_token}"},
                        params=params,
                    )
                else:
                    response = await client.request(
                        method,
                        url,
                        headers={"Authorization": f"Bearer {self._access_token}"},
                        params=params,
                    )
            except httpx.HTTPError as exc:
                raise ConnectorError(f"Google Drive API network error: {exc}", retriable=True) from exc

            if response.status_code == 401 and attempt == 0 and self._credentials.get("refresh_token"):
                await self._refresh_access_token(client)
                continue
            if response.status_code == 429:
                retry_after = int(response.headers.get("Retry-After", "30")) if str(response.headers.get("Retry-After", "")).isdigit() else 30
                raise ConnectorError(
                    "Google Drive API rate limit reached.",
                    retriable=True,
                    status_code=429,
                    retry_after_seconds=retry_after,
                )
            if response.status_code in {401, 403}:
                raise ConnectorError(
                    "Google Drive credentials are invalid or lack file read permissions.",
                    retriable=False,
                    status_code=response.status_code,
                )
            if response.status_code >= 500:
                raise ConnectorError(
                    f"Google Drive server error ({response.status_code}).",
                    retriable=True,
                    status_code=response.status_code,
                )
            if response.status_code >= 400:
                raise ConnectorError(
                    f"Google Drive API error ({response.status_code}).",
                    retriable=False,
                    status_code=response.status_code,
                )
            return response

        raise ConnectorError("Google Drive authentication failed after token refresh.")

    async def validate_credentials(self) -> None:
        if not self._access_token and not self._credentials.get("refresh_token"):
            raise ConnectorError("Google Drive connector requires an 'access_token' or 'refresh_token'.")
        async with managed_http_client(httpx.AsyncClient, timeout=15.0) as client:
            await self._request(client, "GET", "/about", params={"fields": "user(emailAddress)"})

    async def _download_file(self, client: httpx.AsyncClient, file_meta: dict[str, Any]) -> ExternalDocument | None:
        file_id = str(file_meta.get("id") or "").strip()
        mime_type = str(file_meta.get("mimeType") or "").strip()
        name = str(file_meta.get("name") or file_id).strip()
        web_url = str(file_meta.get("webViewLink") or "") or None
        modified_at = _parse_iso_datetime(file_meta.get("modifiedTime"))

        if mime_type in _GOOGLE_EXPORT_TYPES:
            export_mime, stored_media, suffix = _GOOGLE_EXPORT_TYPES[mime_type]
            response = await self._request(
                client,
                "GET",
                f"/files/{file_id}/export",
                params={"mimeType": export_mime},
            )
            text = response.text.strip()
            if not text:
                return None
            source_name = name if name.lower().endswith(suffix) else f"{name[:180]}{suffix}"
            return ExternalDocument(
                external_id=file_id,
                source_name=source_name[:255],
                source_type=ItemSourceType.GDRIVE,
                raw_text=text,
                media_type=stored_media,
                external_url=web_url,
                source_updated_at=modified_at,
                content_hash=sha256(text.encode("utf-8")).hexdigest(),
            )

        if mime_type in _SUPPORTED_DOWNLOAD_MIMES:
            suffix = _SUPPORTED_DOWNLOAD_MIMES[mime_type]
            try:
                response = await self._request(
                    client,
                    "GET",
                    f"/files/{file_id}",
                    params={"alt": "media"},
                    max_bytes=_MAX_DOWNLOAD_BYTES,
                )
            except ResponseSizeLimitExceeded as exc:
                raise ConnectorError(
                    f"Google Drive file '{name}' exceeds maximum allowed size ({_MAX_DOWNLOAD_BYTES} bytes)."
                ) from exc
            raw_bytes = response.content
            if not raw_bytes:
                return None
            if len(raw_bytes) > _MAX_DOWNLOAD_BYTES:
                raise ConnectorError(
                    f"Google Drive file '{name}' exceeds maximum allowed size ({_MAX_DOWNLOAD_BYTES} bytes)."
                )
            source_name = name if name.lower().endswith(suffix) else f"{name[:180]}{suffix}"
            if mime_type in {"text/plain", "text/markdown"}:
                text = raw_bytes.decode("utf-8", errors="replace").strip()
                if not text:
                    return None
                return ExternalDocument(
                    external_id=file_id,
                    source_name=source_name[:255],
                    source_type=ItemSourceType.GDRIVE,
                    raw_text=text,
                    media_type=mime_type,
                    external_url=web_url,
                    source_updated_at=modified_at,
                    content_hash=sha256(text.encode("utf-8")).hexdigest(),
                )
            return ExternalDocument(
                external_id=file_id,
                source_name=source_name[:255],
                source_type=ItemSourceType.GDRIVE,
                file_bytes=raw_bytes,
                media_type=mime_type,
                external_url=web_url,
                source_updated_at=modified_at,
                content_hash=sha256(raw_bytes).hexdigest(),
            )

        return None

    async def fetch_changes(self, cursor: str | None = None) -> FetchResult:
        folder_id = str(self._config.get("folder_id") or "").strip() or None
        max_files = max(1, min(int(self._config.get("max_files") or 50), 200))

        documents: list[ExternalDocument] = []
        deleted_ids: list[str] = []

        async with managed_http_client(httpx.AsyncClient, timeout=30.0) as client:
            if not cursor:
                token_resp = await self._request(client, "GET", "/changes/startPageToken")
                next_cursor = str(token_resp.json().get("startPageToken") or "") or None

                files: list[dict[str, Any]] = []
                folder_queue: list[str | None] = [folder_id]
                visited_folders: set[str] = {folder_id} if folder_id else set()
                max_folders = 25

                while folder_queue and len(files) < max_files:
                    current_folder = folder_queue.pop(0)
                    query_parts = ["trashed = false"]
                    if current_folder:
                        safe_folder = current_folder.replace("'", "\\'")
                        query_parts.append(f"'{safe_folder}' in parents")

                    list_page_token: str | None = None
                    while len(files) < max_files:
                        params: dict[str, Any] = {
                            "q": " and ".join(query_parts),
                            "pageSize": min(100, max_files - len(files)),
                            "fields": "nextPageToken,files(id,name,mimeType,modifiedTime,webViewLink,trashed,parents)",
                        }
                        if list_page_token:
                            params["pageToken"] = list_page_token
                        list_resp = await self._request(client, "GET", "/files", params=params)
                        list_payload = list_resp.json()
                        batch = list_payload.get("files") or []
                        for entry in batch:
                            if not isinstance(entry, dict):
                                continue
                            if entry.get("mimeType") == "application/vnd.google-apps.folder":
                                sub_id = str(entry.get("id") or "").strip()
                                if (
                                    current_folder
                                    and sub_id
                                    and sub_id not in visited_folders
                                    and len(visited_folders) < max_folders
                                ):
                                    visited_folders.add(sub_id)
                                    folder_queue.append(sub_id)
                                continue
                            files.append(entry)
                        list_page_token = list_payload.get("nextPageToken")
                        if not list_page_token or not batch:
                            break

                for file_meta in files[:max_files]:
                    try:
                        doc = await self._download_file(client, file_meta)
                    except ConnectorError as exc:
                        if exc.retriable:
                            raise
                        logger.warning(
                            "Skipping Google Drive file %s during initial sync: %s",
                            file_meta.get("id"),
                            exc,
                        )
                        continue
                    if doc is not None:
                        documents.append(doc)
                return FetchResult(
                    documents=documents,
                    deleted_external_ids=[],
                    next_cursor=next_cursor,
                    updated_credentials=dict(self._credentials) if self._credentials_updated else None,
                )

            page_token: str | None = cursor
            new_start_token: str | None = cursor
            processed = 0
            while page_token and processed < max_files:
                changes_resp = await self._request(
                    client,
                    "GET",
                    "/changes",
                    params={
                        "pageToken": page_token,
                        "pageSize": min(100, max_files - processed),
                        "includeRemoved": "true",
                        "fields": "nextPageToken,newStartPageToken,changes(fileId,removed,file(id,name,mimeType,modifiedTime,webViewLink,trashed,parents))",
                    },
                )
                payload = changes_resp.json()
                for change in payload.get("changes") or []:
                    if not isinstance(change, dict):
                        continue
                    file_id = str(change.get("fileId") or "").strip()
                    if not file_id:
                        continue
                    change_file = change.get("file")
                    if change.get("removed") or (isinstance(change_file, dict) and change_file.get("trashed")):
                        deleted_ids.append(file_id)
                        processed += 1
                        continue
                    if not isinstance(change_file, dict):
                        continue
                    if folder_id:
                        parents = change_file.get("parents") or []
                        if folder_id not in parents:
                            # Tombstone if the file was previously synced from this watched folder and moved out.
                            deleted_ids.append(file_id)
                            processed += 1
                            continue
                    try:
                        doc = await self._download_file(client, change_file)
                    except ConnectorError as exc:
                        if exc.retriable:
                            raise
                        logger.warning(
                            "Skipping Google Drive file %s during delta sync: %s",
                            change_file.get("id"),
                            exc,
                        )
                        processed += 1
                        continue
                    if doc is not None:
                        documents.append(doc)
                    processed += 1

                if payload.get("newStartPageToken"):
                    new_start_token = str(payload["newStartPageToken"])
                next_page_token = payload.get("nextPageToken")
                if next_page_token:
                    new_start_token = str(next_page_token)
                page_token = next_page_token

            return FetchResult(
                documents=documents,
                deleted_external_ids=deleted_ids,
                next_cursor=new_start_token,
                updated_credentials=dict(self._credentials) if self._credentials_updated else None,
            )
