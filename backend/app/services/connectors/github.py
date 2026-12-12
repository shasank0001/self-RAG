from __future__ import annotations

import base64
from datetime import UTC, datetime
import json
import logging
from pathlib import PurePosixPath
import re
from typing import Any
from urllib.parse import quote

import httpx

from app.core.http_client import managed_http_client
from app.models.item import ItemSourceType
from app.services.connectors.base import ConnectorError, ExternalDocument, FetchResult
from app.services.connectors.web_crawler import validate_public_http_url

logger = logging.getLogger(__name__)

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9_./-]{1,200}$")
DEFAULT_GITHUB_EXTENSIONS: tuple[str, ...] = (
    ".md",
    ".mdx",
    ".txt",
    ".rst",
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".go",
    ".rs",
    ".java",
    ".yaml",
    ".yml",
    ".json",
    ".toml",
    ".sql",
)
DEFAULT_MAX_FILES = 100
MAX_FILES_CAP = 200
DEFAULT_MAX_FILE_BYTES = 512 * 1024  # 512 KB per text/code file


def validate_github_repo_slug(repo: str) -> str:
    cleaned = (repo or "").strip().removesuffix(".git").strip("/")
    if not _REPO_SLUG_RE.match(cleaned) or ".." in cleaned:
        raise ConnectorError("GitHub repo must be in 'owner/repo' format (e.g. 'fastapi/fastapi').")
    return cleaned


class GitHubConnector:
    """Syncs docs/code from a GitHub repository with commit-SHA + blob-SHA delta cursoring."""

    def __init__(
        self,
        *,
        config: dict[str, Any],
        credentials: dict[str, Any] | None = None,
        api_base_url: str = "https://api.github.com",
        validate_api_url: bool = True,
    ) -> None:
        self._repo = validate_github_repo_slug(str(config.get("repo") or ""))
        raw_branch = str(config.get("branch") or "").strip()
        if raw_branch and (
            not _BRANCH_RE.match(raw_branch)
            or ".." in raw_branch
            or raw_branch.startswith("/")
            or raw_branch.endswith("/")
            or "//" in raw_branch
        ):
            raise ConnectorError("Invalid GitHub branch name.")
        self._branch = raw_branch or None

        raw_prefix = str(config.get("path_prefix") or "").strip().strip("/")
        if raw_prefix and ".." in PurePosixPath(raw_prefix).parts:
            raise ConnectorError("path_prefix must not contain '..' segments.")
        self._path_prefix = raw_prefix

        raw_exts = config.get("include_extensions")
        if isinstance(raw_exts, list) and raw_exts:
            self._extensions = tuple(
                ext.lower() if ext.startswith(".") else f".{ext.lower()}"
                for ext in (str(x).strip() for x in raw_exts)
                if ext
            )
        else:
            self._extensions = DEFAULT_GITHUB_EXTENSIONS

        self._max_files = max(1, min(int(config.get("max_files") or DEFAULT_MAX_FILES), MAX_FILES_CAP))
        self._max_file_bytes = max(1024, min(int(config.get("max_file_bytes") or DEFAULT_MAX_FILE_BYTES), 5 * 1024 * 1024))

        creds = credentials or {}
        self._token = str(creds.get("token") or creds.get("access_token") or "").strip()

        cleaned_api = (api_base_url or "https://api.github.com").strip().rstrip("/")
        if validate_api_url:
            validate_public_http_url(cleaned_api, resolve_dns=False)
        self._api_base_url = cleaned_api

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "self-rag-atlas-connector/1.0",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _matches_filters(self, path: str, size: int) -> bool:
        if size > self._max_file_bytes:
            return False
        if self._path_prefix and not (path == self._path_prefix or path.startswith(f"{self._path_prefix}/")):
            return False
        lower = path.lower()
        basename = PurePosixPath(lower).name
        if basename in {"readme", "license", "changelog"}:
            return True
        return any(lower.endswith(ext) for ext in self._extensions)

    async def _request_json(self, client: httpx.AsyncClient, path: str) -> dict[str, Any]:
        url = f"{self._api_base_url}{path}"
        try:
            response = await client.get(url, headers=self._headers())
        except httpx.TimeoutException as exc:
            raise ConnectorError("GitHub API request timed out", retriable=True) from exc
        except httpx.RequestError as exc:
            raise ConnectorError(f"GitHub API request failed: {exc}", retriable=True) from exc

        if response.status_code == 401:
            raise ConnectorError("GitHub authentication failed; check personal access token.", status_code=401)
        if response.status_code == 403:
            retry_after = response.headers.get("Retry-After")
            raise ConnectorError(
                "GitHub API forbidden or rate limit exceeded.",
                retriable=True,
                status_code=403,
                retry_after_seconds=int(retry_after) if retry_after and retry_after.isdigit() else None,
            )
        if response.status_code == 404:
            raise ConnectorError(f"GitHub resource not found: {self._repo}", status_code=404)
        if response.status_code >= 500:
            raise ConnectorError(f"GitHub API returned HTTP {response.status_code}", retriable=True, status_code=response.status_code)
        if response.status_code >= 400:
            raise ConnectorError(f"GitHub API returned HTTP {response.status_code}", status_code=response.status_code)

        payload = response.json()
        if not isinstance(payload, dict):
            raise ConnectorError("GitHub API returned malformed JSON object")
        return payload

    async def validate_credentials(self) -> None:
        async with managed_http_client(httpx.AsyncClient, timeout=15.0) as client:
            await self._request_json(client, f"/repos/{self._repo}")

    @staticmethod
    def _parse_cursor(cursor: str | None) -> tuple[str | None, dict[str, str]]:
        if not cursor:
            return None, {}
        try:
            data = json.loads(cursor)
            if isinstance(data, dict):
                commit_sha = str(data.get("commit_sha") or "") or None
                files_raw = data.get("files")
                files = (
                    {str(k): str(v) for k, v in files_raw.items()}
                    if isinstance(files_raw, dict)
                    else {}
                )
                return commit_sha, files
        except ValueError:
            logger.debug("Ignoring malformed GitHub connector cursor; triggering fresh scan")
        return None, {}

    async def fetch_changes(self, cursor: str | None = None) -> FetchResult:
        prev_commit_sha, prev_files = self._parse_cursor(cursor)

        async with managed_http_client(httpx.AsyncClient, timeout=20.0) as client:
            branch = self._branch
            if branch and (".." in branch or branch.startswith("/") or branch.endswith("/") or any(ord(c) < 32 for c in branch)):
                raise ConnectorError(f"Invalid GitHub branch name: {branch!r}")
            if not branch:
                repo_meta = await self._request_json(client, f"/repos/{self._repo}")
                branch = str(repo_meta.get("default_branch") or "main")

            commit_meta = await self._request_json(
                client,
                f"/repos/{self._repo}/commits/{quote(branch, safe='')}",
            )
            head_sha = str(commit_meta.get("sha") or "").strip()
            if not head_sha:
                raise ConnectorError("GitHub commits API did not return a commit SHA")

            if prev_commit_sha and head_sha == prev_commit_sha:
                return FetchResult(
                    documents=[],
                    deleted_external_ids=[],
                    next_cursor=cursor,
                )

            tree_meta = await self._request_json(
                client,
                f"/repos/{self._repo}/git/trees/{head_sha}?recursive=1",
            )
            tree_entries = tree_meta.get("tree")
            if not isinstance(tree_entries, list):
                raise ConnectorError("GitHub git tree response missing entries")
            tree_truncated = bool(tree_meta.get("truncated", False))

            current_files: dict[str, str] = {}
            blobs_to_fetch: list[tuple[str, str]] = []
            hit_max_files = False
            for entry in tree_entries:
                if not isinstance(entry, dict) or entry.get("type") != "blob":
                    continue
                path = str(entry.get("path") or "").strip()
                blob_sha = str(entry.get("sha") or "").strip()
                size = int(entry.get("size") or 0)
                if not path or not blob_sha:
                    continue
                if not self._matches_filters(path, size):
                    continue
                if len(current_files) >= self._max_files:
                    hit_max_files = True
                    break
                current_files[path] = blob_sha
                if prev_files.get(path) != blob_sha:
                    blobs_to_fetch.append((path, blob_sha))

            documents: list[ExternalDocument] = []
            now = datetime.now(UTC)
            for path, blob_sha in blobs_to_fetch:
                blob = await self._request_json(client, f"/repos/{self._repo}/git/blobs/{blob_sha}")
                raw_b64 = str(blob.get("content") or "")
                encoding = str(blob.get("encoding") or "base64").lower()
                if encoding == "base64":
                    try:
                        raw_bytes = base64.b64decode(raw_b64)
                    except ValueError:
                        continue
                else:
                    raw_bytes = raw_b64.encode("utf-8")

                if len(raw_bytes) > self._max_file_bytes:
                    continue
                try:
                    decoded_text = raw_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                if not decoded_text.strip():
                    continue

                ext = PurePosixPath(path).suffix.lower()
                media_type = "text/markdown" if ext in {".md", ".mdx"} else "text/plain"
                documents.append(
                    ExternalDocument(
                        external_id=f"github:{self._repo}:{path}",
                        source_name=f"{self._repo}/{path}",
                        source_type=ItemSourceType.GITHUB,
                        raw_text=decoded_text,
                        media_type=media_type,
                        external_url=f"https://github.com/{self._repo}/blob/{branch}/{path}",
                        source_updated_at=now,
                    )
                )

            # Only tombstone removed paths if the repository tree scan was complete (never on truncated/capped scans).
            if tree_truncated or hit_max_files:
                deleted_external_ids = []
                merged_cursor_files = {**prev_files, **current_files}
            else:
                deleted_external_ids = [
                    f"github:{self._repo}:{old_path}"
                    for old_path in sorted(prev_files.keys())
                    if old_path not in current_files
                ]
                merged_cursor_files = current_files
            next_cursor = json.dumps(
                {"commit_sha": head_sha, "files": merged_cursor_files},
                separators=(",", ":"),
                sort_keys=True,
            )
            return FetchResult(
                documents=documents,
                deleted_external_ids=deleted_external_ids,
                next_cursor=next_cursor,
            )
