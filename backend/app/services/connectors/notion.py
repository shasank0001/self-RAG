from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any

import httpx

from app.core.http_client import managed_http_client
from app.models.item import ItemSourceType
from app.services.connectors.base import ConnectorError, ExternalDocument, FetchResult

NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"


def _rich_text_to_plain(items: list[dict[str, Any]] | None) -> str:
    if not items:
        return ""
    parts: list[str] = []
    for item in items:
        text = item.get("plain_text")
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts).strip()


def _extract_page_title(page: dict[str, Any]) -> str:
    properties = page.get("properties")
    if isinstance(properties, dict):
        for prop in properties.values():
            if isinstance(prop, dict) and prop.get("type") == "title":
                title = _rich_text_to_plain(prop.get("title"))
                if title:
                    return title
    return f"notion-page-{str(page.get('id', 'untitled'))[:8]}"


def notion_blocks_to_markdown(blocks: list[dict[str, Any]], *, page_title: str) -> str:
    lines: list[str] = [f"# {page_title}"]
    for block in blocks:
        block_type = str(block.get("type") or "")
        payload = block.get(block_type)
        if not isinstance(payload, dict):
            continue
        text = _rich_text_to_plain(payload.get("rich_text"))

        if block_type == "heading_1" and text:
            lines.append(f"\n# {text}")
        elif block_type == "heading_2" and text:
            lines.append(f"\n## {text}")
        elif block_type == "heading_3" and text:
            lines.append(f"\n### {text}")
        elif block_type == "paragraph" and text:
            lines.append(text)
        elif block_type == "bulleted_list_item" and text:
            lines.append(f"- {text}")
        elif block_type == "numbered_list_item" and text:
            lines.append(f"1. {text}")
        elif block_type == "to_do" and text:
            checked = "x" if payload.get("checked") else " "
            lines.append(f"- [{checked}] {text}")
        elif block_type == "quote" and text:
            lines.append(f"> {text}")
        elif block_type == "callout" and text:
            lines.append(f"> {text}")
        elif block_type == "code" and text:
            language = str(payload.get("language") or "").strip()
            lines.append(f"\n```{language}\n{text}\n```")
        elif block_type == "table_row":
            cells = payload.get("cells")
            if isinstance(cells, list):
                rendered = [_rich_text_to_plain(cell).replace("|", "\\|") for cell in cells]
                lines.append("| " + " | ".join(rendered) + " |")

    body = "\n\n".join(part for part in lines if part.strip())
    return re.sub(r"\n{3,}", "\n\n", body).strip()


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


class NotionConnector:
    """Incremental Notion REST API connector converting page blocks to structured Markdown."""

    def __init__(self, *, config: dict[str, Any], credentials: dict[str, Any]) -> None:
        self._config = config
        self._credentials = credentials

    def _headers(self) -> dict[str, str]:
        token = str(self._credentials.get("token") or self._credentials.get("access_token") or "").strip()
        if not token:
            raise ConnectorError("Notion connector requires a 'token' credential.")
        return {
            "Authorization": f"Bearer {token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        }

    async def _request(
        self,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{NOTION_API_BASE}{path}"
        try:
            response = await client.request(
                method,
                url,
                headers=self._headers(),
                json=json_body,
                params=params,
            )
        except httpx.HTTPError as exc:
            raise ConnectorError(f"Notion API network error: {exc}", retriable=True) from exc

        if response.status_code == 429:
            retry_after = int(response.headers.get("Retry-After", "30")) if str(response.headers.get("Retry-After", "")).isdigit() else 30
            raise ConnectorError("Notion API rate limit reached.", retriable=True, status_code=429, retry_after_seconds=retry_after)
        if response.status_code in {401, 403}:
            raise ConnectorError("Notion token is invalid or lacks page access.", retriable=False, status_code=response.status_code)
        if response.status_code >= 500:
            raise ConnectorError(f"Notion API server error ({response.status_code}).", retriable=True, status_code=response.status_code)
        if response.status_code >= 400:
            raise ConnectorError(f"Notion API error ({response.status_code}).", retriable=False, status_code=response.status_code)

        payload = response.json()
        if not isinstance(payload, dict):
            raise ConnectorError("Unexpected Notion API response shape.")
        return payload

    async def validate_credentials(self) -> None:
        async with managed_http_client(httpx.AsyncClient, timeout=15.0) as client:
            await self._request(client, "GET", "/users/me")

    async def _fetch_page_blocks(
        self,
        client: httpx.AsyncClient,
        page_id: str,
        *,
        depth: int = 0,
        max_depth: int = 4,
    ) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        next_cursor: str | None = None
        for _ in range(20):
            params: dict[str, Any] = {"page_size": 100}
            if next_cursor:
                params["start_cursor"] = next_cursor
            data = await self._request(client, "GET", f"/blocks/{page_id}/children", params=params)
            results = data.get("results")
            if isinstance(results, list):
                for item in results:
                    if not isinstance(item, dict):
                        continue
                    blocks.append(item)
                    child_id = str(item.get("id") or "").strip()
                    block_type = str(item.get("type") or "")
                    if (
                        child_id
                        and item.get("has_children")
                        and depth < max_depth
                        and block_type not in {"child_page", "child_database"}
                    ):
                        nested = await self._fetch_page_blocks(
                            client,
                            child_id,
                            depth=depth + 1,
                            max_depth=max_depth,
                        )
                        blocks.extend(nested)
            if not data.get("has_more"):
                break
            next_cursor = data.get("next_cursor")
            if not next_cursor:
                break
        return blocks

    async def fetch_changes(self, cursor: str | None = None) -> FetchResult:
        since = _parse_iso_datetime(cursor)
        max_pages = max(1, min(int(self._config.get("max_pages") or 50), 200))
        search_query = str(self._config.get("query") or "").strip()

        documents: list[ExternalDocument] = []
        deleted_ids: list[str] = []
        latest_edited: datetime | None = since
        next_cursor_token: str | None = None
        scanned = 0

        async with managed_http_client(httpx.AsyncClient, timeout=20.0) as client:
            while scanned < max_pages:
                body: dict[str, Any] = {
                    "filter": {"property": "object", "value": "page"},
                    "sort": {"direction": "descending", "timestamp": "last_edited_time"},
                    "page_size": min(50, max_pages - scanned),
                }
                if search_query:
                    body["query"] = search_query
                if next_cursor_token:
                    body["start_cursor"] = next_cursor_token

                data = await self._request(client, "POST", "/search", json_body=body)
                results = data.get("results")
                if not isinstance(results, list) or not results:
                    break

                reached_cursor = False
                for page in results:
                    if not isinstance(page, dict):
                        continue
                    page_id = str(page.get("id") or "").strip()
                    if not page_id:
                        continue
                    edited_at = _parse_iso_datetime(page.get("last_edited_time"))
                    if edited_at and (latest_edited is None or edited_at > latest_edited):
                        latest_edited = edited_at
                    if since and edited_at and edited_at < (since - timedelta(minutes=1)):
                        reached_cursor = True
                        break

                    scanned += 1
                    if page.get("archived") or page.get("in_trash"):
                        deleted_ids.append(page_id)
                        continue

                    title = _extract_page_title(page)
                    blocks = await self._fetch_page_blocks(client, page_id)
                    markdown = notion_blocks_to_markdown(blocks, page_title=title)
                    safe_name = re.sub(r"[^a-zA-Z0-9._ -]+", "", title).strip() or page_id
                    if not safe_name.lower().endswith(".md"):
                        safe_name = f"{safe_name[:180]}.md"

                    documents.append(
                        ExternalDocument(
                            external_id=page_id,
                            source_name=safe_name[:255],
                            source_type=ItemSourceType.NOTION,
                            raw_text=markdown,
                            media_type="text/markdown",
                            external_url=str(page.get("url") or "") or None,
                            source_updated_at=edited_at,
                            content_hash=sha256(markdown.encode("utf-8")).hexdigest(),
                        )
                    )

                if reached_cursor or not data.get("has_more"):
                    break
                next_cursor_token = data.get("next_cursor")
                if not next_cursor_token:
                    break

        return FetchResult(
            documents=documents,
            deleted_external_ids=deleted_ids,
            next_cursor=latest_edited.isoformat() if latest_edited else cursor,
        )
