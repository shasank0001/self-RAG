from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
import xml.etree.ElementTree as ET
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any
from urllib.parse import urldefrag, urljoin, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup, Tag

from app.core.http_client import ResponseSizeLimitExceeded, managed_http_client, read_bounded_response
from app.models.item import ItemSourceType
from app.services.connectors.base import ConnectorError, ExternalDocument, FetchResult

_BLOCKED_HOSTNAMES = {"localhost", "localhost.localdomain", "metadata.google.internal"}
_MAX_REDIRECTS = 5
_MAX_RESPONSE_BYTES = 5 * 1024 * 1024
_SKIP_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico",
    ".css", ".js", ".woff", ".woff2", ".ttf", ".zip", ".tar", ".gz",
    ".mp4", ".mp3", ".avi", ".mov",
}


def _is_disallowed_ip(raw_ip: str) -> bool:
    try:
        ip = ipaddress.ip_address(raw_ip)
    except ValueError:
        return False
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _validate_url_syntax_and_host(url: str) -> tuple[str, str, int]:
    trimmed = url.strip()
    parsed = urlparse(trimmed)
    if parsed.scheme not in {"http", "https"}:
        raise ConnectorError("Web crawler URL must use http:// or https://.")
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise ConnectorError("Web crawler URL is missing a hostname.")
    if hostname in _BLOCKED_HOSTNAMES or hostname.endswith(".local") or hostname.endswith(".internal"):
        raise ConnectorError("Web crawler cannot access local or internal hostnames.")
    try:
        ipaddress.ip_address(hostname)
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False
    if not is_ip_literal and "." not in hostname:
        raise ConnectorError("Web crawler cannot access local or internal hostnames.")
    if _is_disallowed_ip(hostname):
        raise ConnectorError("Web crawler cannot access private, loopback, or non-global IP addresses.")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    clean_url, _ = urldefrag(trimmed)
    return clean_url, hostname, port


@dataclass(frozen=True, slots=True)
class ResolvedPublicTarget:
    url: str
    hostname: str
    port: int
    pinned_ip: str | None = None


def build_pinned_http_request(
    url: str,
    *,
    pinned_ip: str | None,
    headers: dict[str, str] | None = None,
) -> tuple[str, dict[str, str], dict[str, Any] | None]:
    """Rewrite a validated URL to connect directly to its pinned IP while preserving Host and TLS SNI."""
    req_headers = dict(headers or {})
    if not pinned_ip:
        return url, req_headers, None

    parsed = urlparse(url)
    hostname = (parsed.hostname or "").strip()
    ip_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    pinned_netloc = f"{ip_host}:{parsed.port}" if parsed.port is not None else ip_host
    pinned_url = urlunparse((parsed.scheme, pinned_netloc, parsed.path, parsed.params, parsed.query, ""))
    if hostname:
        host_header = f"[{hostname}]" if ":" in hostname else hostname
        if parsed.port is not None:
            host_header = f"{host_header}:{parsed.port}"
        req_headers["Host"] = host_header
    # Prevent keep-alive TLS connection reuse across distinct virtual hosts sharing a CDN IP.
    req_headers.setdefault("Connection", "close")
    extensions: dict[str, Any] | None = {"sni_hostname": hostname} if parsed.scheme == "https" and hostname else None
    return pinned_url, req_headers, extensions


def _extract_validated_ips(infos: list[Any], hostname: str) -> list[str]:
    if not infos:
        raise ConnectorError(f"Web crawler resolved no addresses for {hostname!r}.")
    validated_ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0])
        if _is_disallowed_ip(ip_str):
            raise ConnectorError("Web crawler target resolves to a disallowed non-global IP address.")
        if ip_str not in validated_ips:
            validated_ips.append(ip_str)
    if not validated_ips:
        raise ConnectorError(f"Web crawler resolved no addresses for {hostname!r}.")
    # Prefer IPv4 addresses before IPv6 so IPv4-only hosts/containers don't fail on AAAA-first DNS responses.
    validated_ips.sort(key=lambda ip: ":" in ip)
    return validated_ips


def validate_public_http_url(url: str, *, resolve_dns: bool = True) -> str:
    clean_url, hostname, port = _validate_url_syntax_and_host(url)
    if resolve_dns:
        try:
            infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ConnectorError(f"Web crawler could not resolve target hostname {hostname!r}.") from exc
        _extract_validated_ips(infos, hostname)
    return clean_url


async def resolve_public_http_url_async(url: str, *, resolve_dns: bool = True) -> ResolvedPublicTarget:
    clean_url, hostname, port = _validate_url_syntax_and_host(url)
    pinned_ip: str | None = None
    if resolve_dns:
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ConnectorError(f"Web crawler could not resolve target hostname {hostname!r}.") from exc
        validated_ips = _extract_validated_ips(infos, hostname)
        pinned_ip = validated_ips[0]
    return ResolvedPublicTarget(url=clean_url, hostname=hostname, port=port, pinned_ip=pinned_ip)


async def validate_public_http_url_async(url: str, *, resolve_dns: bool = True) -> str:
    target = await resolve_public_http_url_async(url, resolve_dns=resolve_dns)
    return target.url


def html_to_markdown(html: str, *, fallback_title: str = "") -> tuple[str, str]:
    """Convert an HTML page into clean structure-preserving Markdown suitable for structural chunking."""
    soup = BeautifulSoup(html, "html.parser")
    page_title = ""
    if soup.title and soup.title.string:
        page_title = soup.title.string.strip()
    title = page_title or fallback_title or "Untitled page"

    for tag_name in ("script", "style", "noscript", "nav", "footer", "aside", "svg", "iframe"):
        for element in soup.find_all(tag_name):
            element.decompose()

    root: Tag = soup.find("main") or soup.find("article") or soup.body or soup

    lines: list[str] = []
    seen_h1 = False

    def render_table(table: Tag) -> list[str]:
        rows: list[list[str]] = []
        for tr in table.find_all("tr"):
            cells = [
                re.sub(r"\s+", " ", cell.get_text(" ", strip=True)).replace("|", "\\|")
                for cell in tr.find_all(["th", "td"])
            ]
            if any(cells):
                rows.append(cells)
        if not rows:
            return []
        col_count = max(len(r) for r in rows)
        normalized = [r + [""] * (col_count - len(r)) for r in rows]
        out = [
            "| " + " | ".join(normalized[0]) + " |",
            "| " + " | ".join(["---"] * col_count) + " |",
        ]
        for row in normalized[1:]:
            out.append("| " + " | ".join(row) + " |")
        return out

    for node in root.find_all(
        ["h1", "h2", "h3", "h4", "p", "pre", "ul", "ol", "table", "blockquote"],
        recursive=True,
    ):
        # Skip elements nested inside an already-rendered block container (table/pre/blockquote/list).
        if node.find_parent(["pre", "table"]) is not None:
            continue
        if node.name == "p" and node.find_parent(["li", "blockquote"]) is not None:
            continue

        if node.name in {"h1", "h2", "h3", "h4"}:
            text = re.sub(r"\s+", " ", node.get_text(" ", strip=True))
            if not text:
                continue
            level = int(node.name[1])
            if level == 1:
                seen_h1 = True
            lines.append(f"\n{'#' * level} {text}\n")
        elif node.name == "pre":
            code = node.get_text()
            if code.strip():
                lines.append(f"\n```\n{code.strip()}\n```\n")
        elif node.name == "table":
            table_lines = render_table(node)
            if table_lines:
                lines.append("\n" + "\n".join(table_lines) + "\n")
        elif node.name in {"ul", "ol"}:
            if node.find_parent(["ul", "ol"]) is not None:
                continue
            items: list[str] = []
            for idx, li in enumerate(node.find_all("li", recursive=False), start=1):
                item_text = re.sub(r"\s+", " ", li.get_text(" ", strip=True))
                if item_text:
                    prefix = f"{idx}." if node.name == "ol" else "-"
                    items.append(f"{prefix} {item_text}")
            if items:
                lines.append("\n" + "\n".join(items) + "\n")
        elif node.name == "blockquote":
            quote_text = re.sub(r"\s+", " ", node.get_text(" ", strip=True))
            if quote_text:
                lines.append(f"\n> {quote_text}\n")
        else:
            text = re.sub(r"\s+", " ", node.get_text(" ", strip=True))
            if text:
                lines.append(text)

    if not lines:
        fallback = re.sub(r"\s+", " ", root.get_text(" ", strip=True))
        if fallback:
            lines.append(fallback)

    body = "\n\n".join(part.strip() for part in lines if part.strip())
    if title and not seen_h1:
        body = f"# {title}\n\n{body}" if body else f"# {title}"
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return title, body


def _source_name_from_url(url: str, title: str) -> str:
    parsed = urlparse(url)
    slug = parsed.path.strip("/").replace("/", "_")
    if slug:
        slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", slug).strip("-")
    base = slug or re.sub(r"[^a-zA-Z0-9._-]+", "-", title.lower()).strip("-") or parsed.netloc
    if not base.endswith(".md"):
        base = f"{base[:180]}.md"
    return base[:255]


def _extract_same_origin_links(base_url: str, html: str, path_prefix: str | None) -> list[str]:
    base_parsed = urlparse(base_url)
    soup = BeautifulSoup(html, "html.parser")
    links: list[str] = []
    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if not href or href.startswith(("mailto:", "javascript:", "tel:", "#")):
            continue
        resolved, _ = urldefrag(urljoin(base_url, href))
        parsed = urlparse(resolved)
        if parsed.scheme not in {"http", "https"}:
            continue
        if parsed.netloc.lower() != base_parsed.netloc.lower():
            continue
        if path_prefix and not parsed.path.startswith(path_prefix):
            continue
        lower_path = parsed.path.lower()
        if any(lower_path.endswith(ext) for ext in _SKIP_EXTENSIONS):
            continue
        links.append(resolved)
    return links


def _parse_sitemap_urls(xml_text: str, *, allowed_host: str, path_prefix: str | None, max_pages: int) -> list[str]:
    upper_sample = xml_text[:4096].upper()
    if "<!DOCTYPE" in upper_sample or "<!ENTITY" in upper_sample:
        raise ConnectorError("Sitemap XML contains disallowed DOCTYPE or ENTITY declarations.")
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ConnectorError("Sitemap XML could not be parsed.") from exc

    urls: list[str] = []
    for elem in root.iter():
        if elem.tag.endswith("loc") and elem.text:
            candidate, _ = urldefrag(elem.text.strip())
            parsed = urlparse(candidate)
            if parsed.scheme not in {"http", "https"}:
                continue
            if parsed.netloc.lower() != allowed_host.lower():
                continue
            if path_prefix and not parsed.path.startswith(path_prefix):
                continue
            if candidate not in urls:
                urls.append(candidate)
            if len(urls) >= max_pages:
                break
    return urls


class WebCrawlerConnector:
    """Zero-OAuth web & documentation crawler with SSRF protection, HTML-to-Markdown, and delta sync."""

    def __init__(
        self,
        *,
        config: dict[str, Any],
        max_pages_limit: int = 25,
        resolve_dns: bool = True,
    ) -> None:
        self._config = config
        self._max_pages_limit = max(1, max_pages_limit)
        self._resolve_dns = resolve_dns

    def _parse_config_options(self) -> tuple[str, str, int, str | None]:
        raw_url = str(self._config.get("url") or "").strip()
        if not raw_url:
            raise ConnectorError("Web crawler requires a 'url' in configuration.")
        mode = str(self._config.get("mode") or "crawl").strip().lower()
        if mode not in {"single", "crawl", "sitemap"}:
            raise ConnectorError("Web crawler 'mode' must be one of: single, crawl, sitemap.")
        requested_max = int(self._config.get("max_pages") or 15)
        max_pages = max(1, min(requested_max, self._max_pages_limit))
        path_prefix_raw = self._config.get("path_prefix")
        path_prefix = str(path_prefix_raw).strip() if path_prefix_raw else None
        if path_prefix and not path_prefix.startswith("/"):
            path_prefix = f"/{path_prefix}"
        return raw_url, mode, max_pages, path_prefix

    def _validated_config(self) -> tuple[str, str, int, str | None]:
        raw_url, mode, max_pages, path_prefix = self._parse_config_options()
        url = validate_public_http_url(raw_url, resolve_dns=self._resolve_dns)
        return url, mode, max_pages, path_prefix

    async def _validated_config_async(self) -> tuple[str, str, int, str | None]:
        raw_url, mode, max_pages, path_prefix = self._parse_config_options()
        url = await validate_public_http_url_async(raw_url, resolve_dns=self._resolve_dns)
        return url, mode, max_pages, path_prefix

    async def validate_credentials(self) -> None:
        await self._validated_config_async()

    async def _fetch_url(self, client: httpx.AsyncClient, url: str) -> httpx.Response:
        target = await resolve_public_http_url_async(url, resolve_dns=self._resolve_dns)
        current = target.url
        base_headers = {"User-Agent": "SelfRAG-KnowledgeBot/1.0 (+https://github.com/shasank0001/self-RAG)"}

        for _hop in range(_MAX_REDIRECTS + 1):
            request_url, req_headers, extensions = build_pinned_http_request(
                current,
                pinned_ip=target.pinned_ip,
                headers=base_headers,
            )
            extra_kwargs: dict[str, Any] = {}
            if extensions is not None:
                extra_kwargs["extensions"] = extensions
            try:
                response = await read_bounded_response(
                    client,
                    "GET",
                    request_url,
                    max_bytes=_MAX_RESPONSE_BYTES,
                    headers=req_headers,
                    follow_redirects=False,
                    **extra_kwargs,
                )
            except ResponseSizeLimitExceeded as exc:
                raise ConnectorError(
                    f"Page at {current} exceeded maximum allowed size ({_MAX_RESPONSE_BYTES} bytes)."
                ) from exc
            except httpx.HTTPError as exc:
                raise ConnectorError(f"Network error fetching {current}: {exc}", retriable=True) from exc

            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                if not location:
                    return response
                next_url = urljoin(current, location.strip())
                target = await resolve_public_http_url_async(next_url, resolve_dns=self._resolve_dns)
                current = target.url
                continue

            if response.status_code == 429:
                retry_after = (
                    int(response.headers.get("Retry-After", "30"))
                    if str(response.headers.get("Retry-After", "")).isdigit()
                    else 30
                )
                raise ConnectorError(
                    f"Rate limited while fetching {current}",
                    retriable=True,
                    status_code=429,
                    retry_after_seconds=retry_after,
                )
            if response.status_code >= 500:
                raise ConnectorError(
                    f"Upstream server error ({response.status_code}) fetching {current}",
                    retriable=True,
                    status_code=response.status_code,
                )
            if len(response.content) > _MAX_RESPONSE_BYTES:
                raise ConnectorError(
                    f"Page at {current} exceeded maximum allowed size ({_MAX_RESPONSE_BYTES} bytes)."
                )
            return response

        raise ConnectorError(f"Too many redirects while fetching {url}.")

    async def fetch_changes(self, cursor: str | None = None) -> FetchResult:
        root_url, mode, max_pages, path_prefix = await self._validated_config_async()
        previous_hashes: dict[str, str] = {}
        if cursor:
            try:
                parsed_cursor = json.loads(cursor)
                if isinstance(parsed_cursor, dict) and isinstance(parsed_cursor.get("pages"), dict):
                    previous_hashes = {
                        str(k): str(v) for k, v in parsed_cursor["pages"].items()
                    }
            except json.JSONDecodeError:
                previous_hashes = {}

        crawled_hashes: dict[str, str] = {}
        explicitly_removed: set[str] = set()
        documents: list[ExternalDocument] = []
        now = datetime.now(UTC)
        hit_page_cap = False

        async with managed_http_client(httpx.AsyncClient, timeout=20.0) as client:
            if mode == "sitemap":
                sitemap_resp = await self._fetch_url(client, root_url)
                if sitemap_resp.status_code >= 400:
                    raise ConnectorError(f"Failed to fetch sitemap ({sitemap_resp.status_code}): {root_url}")
                target_urls = _parse_sitemap_urls(
                    sitemap_resp.text,
                    allowed_host=urlparse(root_url).netloc,
                    path_prefix=path_prefix,
                    max_pages=max_pages,
                )
                queue: deque[str] = deque(target_urls)
            else:
                queue = deque([root_url])

            visited: set[str] = set()
            while queue and len(visited) < max_pages:
                current_url = queue.popleft()
                if current_url in visited:
                    continue
                visited.add(current_url)

                response = await self._fetch_url(client, current_url)
                if response.status_code in {404, 410}:
                    explicitly_removed.add(current_url)
                    if current_url == root_url and not documents:
                        raise ConnectorError(f"Failed to fetch {current_url} (HTTP {response.status_code}).")
                    continue
                if response.status_code >= 400:
                    if current_url == root_url and not documents:
                        raise ConnectorError(f"Failed to fetch {current_url} (HTTP {response.status_code}).")
                    continue

                content_type = response.headers.get("content-type", "").lower()
                raw_body = response.text
                if "html" in content_type or "<html" in raw_body[:512].lower():
                    title, markdown = html_to_markdown(raw_body, fallback_title=current_url)
                    if mode == "crawl":
                        for link in _extract_same_origin_links(current_url, raw_body, path_prefix):
                            if link not in visited and len(visited) + len(queue) < max_pages * 2:
                                queue.append(link)
                elif "text/" in content_type or "markdown" in content_type or "json" in content_type:
                    title = current_url
                    markdown = raw_body.strip()
                else:
                    continue

                if not markdown.strip():
                    continue

                content_hash = sha256(markdown.encode("utf-8")).hexdigest()
                crawled_hashes[current_url] = content_hash

                if previous_hashes.get(current_url) == content_hash:
                    continue

                documents.append(
                    ExternalDocument(
                        external_id=current_url,
                        source_name=_source_name_from_url(current_url, title),
                        source_type=ItemSourceType.WEB,
                        raw_text=markdown,
                        media_type="text/markdown",
                        external_url=current_url,
                        source_updated_at=now,
                        content_hash=content_hash,
                    )
                )

            if queue and len(visited) >= max_pages:
                hit_page_cap = True

        # Only tombstone disappeared URLs when the crawl finished without hitting max_pages,
        # or when a previously crawled URL explicitly returned 404/410.
        if hit_page_cap:
            deleted_ids = [u for u in previous_hashes if u in explicitly_removed]
            merged_hashes = {**previous_hashes, **crawled_hashes}
            for removed_url in deleted_ids:
                merged_hashes.pop(removed_url, None)
        else:
            deleted_ids = [old_url for old_url in previous_hashes if old_url not in crawled_hashes]
            merged_hashes = crawled_hashes

        next_cursor = json.dumps({"pages": merged_hashes}, sort_keys=True)
        return FetchResult(
            documents=documents,
            deleted_external_ids=deleted_ids,
            next_cursor=next_cursor,
        )
