from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest

from app.core.config import Settings
from app.models.bin import Bin
from app.models.item import Item, ItemSourceType
from app.models.memory_and_digest import DigestCadence, DigestRun, DigestRunStatus, DigestSchedule
from app.router.llm_router import LLMRouter, RouterCallResult
from app.services.connectors.gdrive import GoogleDriveConnector
from app.services.digests import _synthesize_digest_with_llm, run_digest


@pytest.mark.asyncio
async def test_gdrive_nested_subfolder_delta_sync_and_shared_drive_params(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_calls: list[tuple[str, dict[str, Any]]] = []

    class FakeSharedDriveClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FakeSharedDriveClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def request(
            self,
            method: str,
            url: str,
            *,
            headers: dict[str, str] | None = None,
            params: dict[str, Any] | None = None,
            **_kwargs: Any,
        ) -> httpx.Response:
            seen_calls.append((url, dict(params or {})))
            if url.endswith("/changes/startPageToken"):
                return httpx.Response(200, json={"startPageToken": "tok-1"})
            if url.endswith("/files"):
                query = (params or {}).get("q", "")
                if "'root-folder' in parents" in query:
                    return httpx.Response(
                        200,
                        json={
                            "files": [
                                {
                                    "id": "sub-1",
                                    "name": "Engineering",
                                    "mimeType": "application/vnd.google-apps.folder",
                                    "parents": ["root-folder"],
                                }
                            ]
                        },
                    )
                if "'sub-1' in parents" in query:
                    return httpx.Response(
                        200,
                        json={
                            "files": [
                                {
                                    "id": "doc-nested",
                                    "name": "design.md",
                                    "mimeType": "text/markdown",
                                    "parents": ["sub-1"],
                                }
                            ]
                        },
                    )
                return httpx.Response(200, json={"files": []})

            if url.endswith("/changes"):
                return httpx.Response(
                    200,
                    json={
                        "newStartPageToken": "tok-2",
                        "changes": [
                            # Edited file in already-known subfolder sub-1 -> must NOT be tombstoned.
                            {
                                "fileId": "doc-nested",
                                "removed": False,
                                "file": {
                                    "id": "doc-nested",
                                    "name": "design.md",
                                    "mimeType": "text/markdown",
                                    "parents": ["sub-1"],
                                    "trashed": False,
                                },
                            },
                            # New file in newly created deep subfolder sub-2 (parent=sub-1 -> root-folder).
                            {
                                "fileId": "doc-deep",
                                "removed": False,
                                "file": {
                                    "id": "doc-deep",
                                    "name": "deep.txt",
                                    "mimeType": "text/plain",
                                    "parents": ["sub-2"],
                                    "trashed": False,
                                },
                            },
                            # File moved outside the watched subtree -> MUST be tombstoned.
                            {
                                "fileId": "doc-moved-out",
                                "removed": False,
                                "file": {
                                    "id": "doc-moved-out",
                                    "name": "moved.txt",
                                    "mimeType": "text/plain",
                                    "parents": ["other-folder"],
                                    "trashed": False,
                                },
                            },
                        ],
                    },
                )

            if url.endswith("/files/sub-2"):
                return httpx.Response(200, json={"id": "sub-2", "parents": ["sub-1"], "trashed": False})
            if url.endswith("/files/other-folder"):
                return httpx.Response(200, json={"id": "other-folder", "parents": ["my-drive"], "trashed": False})
            if url.endswith("/files/my-drive"):
                return httpx.Response(200, json={"id": "my-drive", "parents": [], "trashed": False})
            if url.endswith("/files/doc-nested") and (params or {}).get("alt") == "media":
                return httpx.Response(200, content=b"# Updated nested design")
            if url.endswith("/files/doc-deep") and (params or {}).get("alt") == "media":
                return httpx.Response(200, content=b"Deeply nested file content")
            return httpx.Response(404, json={})

    monkeypatch.setattr(httpx, "AsyncClient", FakeSharedDriveClient)
    connector = GoogleDriveConnector(
        config={"folder_id": "root-folder"},
        credentials={"access_token": "ya29.test"},
    )

    initial = await connector.fetch_changes(cursor=None)
    assert [d.external_id for d in initial.documents] == ["doc-nested"]
    assert initial.next_cursor is not None
    parsed_cursor = json.loads(initial.next_cursor)
    assert parsed_cursor["token"] == "tok-1"
    assert set(parsed_cursor["folders"]) == {"root-folder", "sub-1"}

    delta = await connector.fetch_changes(cursor=initial.next_cursor)
    assert [d.external_id for d in delta.documents] == ["doc-nested", "doc-deep"]
    assert delta.deleted_external_ids == ["doc-moved-out"]
    assert delta.next_cursor is not None
    next_parsed = json.loads(delta.next_cursor)
    assert next_parsed["token"] == "tok-2"
    assert "sub-2" in next_parsed["folders"]

    # Verify Shared Drives flags were passed on list, startPageToken, changes, and file media/meta requests.
    start_calls = [p for u, p in seen_calls if u.endswith("/changes/startPageToken")]
    list_calls = [p for u, p in seen_calls if u.endswith("/files")]
    change_calls = [p for u, p in seen_calls if u.endswith("/changes")]
    media_calls = [p for u, p in seen_calls if "/files/doc-" in u]
    assert start_calls and all(p.get("supportsAllDrives") == "true" for p in start_calls)
    assert list_calls and all(
        p.get("supportsAllDrives") == "true" and p.get("includeItemsFromAllDrives") == "true"
        for p in list_calls
    )
    assert change_calls and all(
        p.get("supportsAllDrives") == "true" and p.get("includeItemsFromAllDrives") == "true"
        for p in change_calls
    )
    assert media_calls and all(p.get("supportsAllDrives") == "true" for p in media_calls)


@pytest.mark.asyncio
async def test_digest_llm_synthesis_works_with_ollama_without_cloud_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_providers: list[str] = []

    async def fake_call_node(
        self: LLMRouter,
        *,
        node_name: str,
        messages: Any,
        timeout_ms: int | None = None,
        **_kwargs: Any,
    ) -> RouterCallResult:
        seen_providers.append(self._pipeline_config.llm.nodes[node_name].provider)
        return RouterCallResult(
            provider="ollama",
            model="llama3.2",
            content="## Executive Summary\nLocal Ollama digest [1].",
            raw_payload={},
            trace=[],
        )

    monkeypatch.setattr(LLMRouter, "call_node", fake_call_node)
    item = SimpleNamespace(
        id=uuid4(),
        source_name="local_notes.md",
        current_version=1,
        change_note="initial",
        raw_text="Ollama local digest test content.",
    )
    now = datetime.now(UTC)
    ollama_only_settings = Settings(
        OPENAI_API_KEY="",
        OPENROUTER_API_KEY="",
        LLM_PROVIDER="ollama",
        LLM_MODEL="llama3.2",
    )

    output = await _synthesize_digest_with_llm(
        schedule_name="Local Ollama Digest",
        cadence=DigestCadence.DAILY,
        window_start=now - timedelta(days=1),
        window_end=now,
        items=[(item, "Local Bin")],  # type: ignore[list-item]
        excerpts_by_item={item.id: "Ollama local digest test content."},
        citations=[{"index": 1, "item_name": "local_notes.md", "version": 1, "bin_title": "Local Bin"}],
        settings=ollama_only_settings,
    )

    assert output is not None
    assert "Local Ollama digest [1]." in output
    assert seen_providers == ["ollama"]


@pytest.mark.asyncio
async def test_run_digest_commits_claim_lock_before_llm_synthesis() -> None:
    events: list[str] = []
    user_id = uuid4()
    bin_id = uuid4()
    schedule_id = uuid4()
    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)

    target_bin = Bin(id=bin_id, user_id=user_id, title="Eng", vector_namespace="ns_eng")
    schedule = DigestSchedule(
        id=schedule_id,
        workspace_id=None,
        bin_id=bin_id,
        created_by=user_id,
        name="Daily Brief",
        cadence=DigestCadence.DAILY,
        enabled=True,
        last_run_at=None,
        last_run_status=None,
    )
    item = Item(
        id=uuid4(),
        user_id=user_id,
        bin_id=bin_id,
        source_type=ItemSourceType.UPLOAD,
        source_name="notes.md",
        raw_text="Key architecture updates.",
        current_version=1,
        updated_at=now - timedelta(hours=1),
    )

    class _RecordingSession:
        def add(self, obj: object) -> None:
            if isinstance(obj, DigestRun) and obj.id is None:
                obj.id = uuid4()

        async def flush(self) -> None:
            return None

        async def commit(self) -> None:
            events.append("commit")

        async def scalar(self, stmt: Any) -> Any:
            if "FROM digest_schedules" in str(stmt):
                return schedule
            return None

        async def scalars(self, stmt: Any) -> list[Any]:
            sql = str(stmt)
            if "FROM bins" in sql:
                return [target_bin]
            if "FROM items" in sql:
                return [item]
            return []

    class _RecordingRouter:
        async def call_node(self, *, node_name: str, messages: Any, timeout_ms: int | None = None) -> Any:
            events.append("llm_call")
            return SimpleNamespace(content="## Executive Summary\nDone [1].")

    run = await run_digest(
        _RecordingSession(),  # type: ignore[arg-type]
        schedule_id=schedule_id,
        trigger="manual",
        now=now,
        llm_router=_RecordingRouter(),
    )
    assert run.status == DigestRunStatus.SUCCEEDED
    # Claim transaction must commit BEFORE llm_call so FOR UPDATE row lock is released prior to network I/O.
    assert events == ["commit", "llm_call", "commit"]


@pytest.mark.asyncio
async def test_gdrive_delta_sync_invalidates_descendants_when_parent_folder_trashed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Trashing/moving subA must invalidate cached child subB so files in subB are tombstoned."""
    connector = GoogleDriveConnector(
        config={"folder_id": "root-folder", "max_files": 50},
        credentials={"access_token": "ya29.test"},
    )
    seed_cursor = json.dumps(
        {"token": "tok-10", "folders": ["root-folder", "subA", "subB"]}
    )

    async def fake_request(
        _client: httpx.AsyncClient,
        _method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> httpx.Response:
        if path == "/changes":
            return httpx.Response(
                200,
                json={
                    "newStartPageToken": "tok-11",
                    "changes": [
                        {
                            "fileId": "subA",
                            "removed": False,
                            "file": {
                                "id": "subA",
                                "name": "Old Dept",
                                "mimeType": "application/vnd.google-apps.folder",
                                "trashed": True,
                                "parents": ["root-folder"],
                            },
                        },
                        {
                            "fileId": "file-in-subB",
                            "removed": False,
                            "file": {
                                "id": "file-in-subB",
                                "name": "secret.md",
                                "mimeType": "text/markdown",
                                "parents": ["subB"],
                            },
                        },
                    ],
                },
            )
        if path == "/files/subB":
            return httpx.Response(200, json={"id": "subB", "parents": ["subA"], "trashed": False})
        if path == "/files/subA":
            return httpx.Response(200, json={"id": "subA", "parents": ["root-folder"], "trashed": True})
        raise AssertionError(f"Unexpected path {path}")

    monkeypatch.setattr(connector, "_request", fake_request)
    result = await connector.fetch_changes(cursor=seed_cursor)
    assert result.documents == []
    assert "subA" in result.deleted_external_ids
    assert "file-in-subB" in result.deleted_external_ids
