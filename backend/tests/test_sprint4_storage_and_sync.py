from __future__ import annotations

import base64
import io
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.core.config import Settings
from app.models.item import ItemSourceType
from app.services.connectors.base import ConnectorError
from app.services.connectors.github import GitHubConnector
from app.services.connectors.local_folder import LocalFolderConnector
from app.services.storage import LocalObjectStore, S3ObjectStore, build_object_store


class _FakeS3Client:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes) -> dict[str, Any]:
        self.objects[(Bucket, Key)] = Body
        return {"ETag": "fake"}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        if (Bucket, Key) not in self.objects:
            err = RuntimeError("NoSuchKey")
            err.response = {"Error": {"Code": "NoSuchKey"}}  # type: ignore[attr-defined]
            raise err
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.objects.pop((Bucket, Key), None)
        return {}


@pytest.mark.asyncio
async def test_s3_object_store_relative_keys_crud_and_safety() -> None:
    fake_client = _FakeS3Client()
    store = S3ObjectStore(
        bucket="atlas-bucket",
        key_prefix="uploads",
        client=fake_client,
    )

    key = await store.put_async(source_name="handbook.pdf", content=b"%PDF-1.7-demo")
    assert key.startswith("uploads/")
    assert key.endswith(".pdf")
    assert not key.startswith("/")
    assert store.resolve_local_path(key) is None

    assert await store.get_async(key) == b"%PDF-1.7-demo"

    # Reject traversal, absolute paths, and prefix escapes
    for bad_key in ("/etc/passwd", "uploads/../secret.txt", "other-prefix/a.txt", "s3://bucket/key"):
        with pytest.raises(ValueError):
            store.get(bad_key)
        with pytest.raises(ValueError):
            store.delete(bad_key)

    await store.delete_async(key)
    with pytest.raises(FileNotFoundError):
        await store.get_async(key)


def test_local_object_store_relative_and_legacy_absolute_paths(tmp_path: Path) -> None:
    store = LocalObjectStore(str(tmp_path / "uploads"))
    rel_key = store.put(source_name="notes.md", content=b"# Notes")
    assert not Path(rel_key).is_absolute()
    assert store.get(rel_key) == b"# Notes"

    # Legacy absolute path inside root still resolves cleanly
    abs_path = store.resolve_local_path(rel_key)
    assert abs_path is not None
    assert store.get(str(abs_path)) == b"# Notes"

    # build_object_store wires STORAGE_BACKEND=s3 cleanly
    s3_store = build_object_store(Settings(STORAGE_BACKEND="s3", S3_BUCKET="my-bucket"))
    assert isinstance(s3_store, S3ObjectStore)


@pytest.mark.asyncio
async def test_github_connector_initial_noop_and_delete_tombstone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state: dict[str, Any] = {
        "sha": "commit-111",
        "tree": [
            {"path": "README.md", "type": "blob", "sha": "blob-readme-1", "size": 25},
            {"path": "docs/guide.md", "type": "blob", "sha": "blob-guide-1", "size": 30},
            {"path": "assets/logo.png", "type": "blob", "sha": "blob-png-1", "size": 400},
        ],
        "blobs": {
            "blob-readme-1": base64.b64encode(b"# Atlas README").decode("ascii"),
            "blob-guide-1": base64.b64encode(b"# Architecture Guide").decode("ascii"),
        },
    }
    blob_fetches: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/acme/atlas":
            return httpx.Response(200, json={"default_branch": "main"})
        if path == "/repos/acme/atlas/commits/main":
            return httpx.Response(200, json={"sha": state["sha"]})
        if path == f"/repos/acme/atlas/git/trees/{state['sha']}":
            return httpx.Response(200, json={"tree": state["tree"]})
        if path.startswith("/repos/acme/atlas/git/blobs/"):
            sha = path.rsplit("/", 1)[-1]
            blob_fetches.append(sha)
            return httpx.Response(200, json={"encoding": "base64", "content": state["blobs"][sha]})
        return httpx.Response(404, json={"message": "not found"})

    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        "app.services.connectors.github.httpx.AsyncClient",
        lambda *a, **kw: orig_client(*a, transport=httpx.MockTransport(handler), **kw),
    )

    connector = GitHubConnector(
        config={"repo": "acme/atlas"},
        credentials={"token": "ghp_test"},
    )
    first = await connector.fetch_changes(cursor=None)
    assert len(first.documents) == 2
    assert all(doc.source_type == ItemSourceType.GITHUB for doc in first.documents)
    assert {doc.external_id for doc in first.documents} == {
        "github:acme/atlas:README.md",
        "github:acme/atlas:docs/guide.md",
    }
    assert first.deleted_external_ids == []
    assert first.next_cursor is not None

    # Same commit SHA -> zero-work no-op
    blob_fetches.clear()
    second = await connector.fetch_changes(cursor=first.next_cursor)
    assert second.documents == []
    assert second.deleted_external_ids == []
    assert blob_fetches == []

    # Commit 2 deletes docs/guide.md and leaves README.md unchanged
    state["sha"] = "commit-222"
    state["tree"] = [
        {"path": "README.md", "type": "blob", "sha": "blob-readme-1", "size": 25},
    ]
    third = await connector.fetch_changes(cursor=second.next_cursor)
    assert third.documents == []
    assert third.deleted_external_ids == ["github:acme/atlas:docs/guide.md"]
    assert blob_fetches == []


@pytest.mark.asyncio
async def test_local_folder_connector_fail_closed_symlink_escape_and_delta(tmp_path: Path) -> None:
    allowed_root = tmp_path / "allowed"
    docs_dir = allowed_root / "team-docs"
    docs_dir.mkdir(parents=True)
    secret_outside = tmp_path / "secret.md"
    secret_outside.write_text("TOP SECRET OUTSIDE ROOT", encoding="utf-8")

    # 1. Fail-closed when LOCAL_FOLDER_CONNECTOR_ROOTS is empty
    disabled = LocalFolderConnector(config={"path": str(docs_dir)}, allowed_roots_csv="")
    with pytest.raises(ConnectorError, match="disabled"):
        await disabled.validate_credentials()

    # 2. Reject folder outside allowlist
    outside_conn = LocalFolderConnector(config={"path": str(tmp_path)}, allowed_roots_csv=str(allowed_root))
    with pytest.raises(ConnectorError, match="outside LOCAL_FOLDER_CONNECTOR_ROOTS"):
        await outside_conn.validate_credentials()

    # 3. Symlink inside docs_dir pointing outside allowed_root must be ignored (never read!)
    (docs_dir / "intro.md").write_text("# Intro\nWelcome to Atlas.", encoding="utf-8")
    escape_link = docs_dir / "escape.md"
    escape_link.symlink_to(secret_outside)

    conn = LocalFolderConnector(config={"path": str(docs_dir)}, allowed_roots_csv=str(allowed_root))
    await conn.validate_credentials()
    res1 = await conn.fetch_changes(cursor=None)
    assert len(res1.documents) == 1
    assert res1.documents[0].external_id == "local:intro.md"
    assert res1.documents[0].source_type == ItemSourceType.LOCAL_FOLDER
    assert res1.deleted_external_ids == []

    # 4. Unchanged second sync returns empty
    res2 = await conn.fetch_changes(cursor=res1.next_cursor)
    assert res2.documents == []
    assert res2.deleted_external_ids == []

    # 5. Deleting intro.md produces tombstone
    (docs_dir / "intro.md").unlink()
    res3 = await conn.fetch_changes(cursor=res2.next_cursor)
    assert res3.documents == []
    assert res3.deleted_external_ids == ["local:intro.md"]


@pytest.mark.asyncio
async def test_github_and_local_folder_ingestion_parsers_and_truncation_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from app.api.v1.routes.documents import download_document
    from app.services.ingestion.parsers import ParserFactory
    from app.services.ingestion.service import _resolve_item_storage_path

    # 1. Both GITHUB and LOCAL_FOLDER raw_text items resolve cleanly without a file path
    for source_type in (ItemSourceType.GITHUB, ItemSourceType.LOCAL_FOLDER):
        item = SimpleNamespace(
            source_type=source_type,
            storage_path=None,
            raw_text="# Synced Heading\n\nBody text.",
            source_name="README.md",
            media_type="text/markdown",
            file_bytes=None,
            metadata_json={},
        )
        assert _resolve_item_storage_path(item) is None
        parser = ParserFactory.create_parser(item)
        parsed = parser.parse(item)
        assert "Synced Heading" in parsed.normalized_text

    # 2. GitHubConnector rejects traversal/invalid branch names
    with pytest.raises(ConnectorError, match="branch"):
        GitHubConnector(config={"repo": "acme/atlas", "branch": "../other"})
    with pytest.raises(ConnectorError, match="branch"):
        GitHubConnector(config={"repo": "acme/atlas", "branch": "/main"})

    # 3. GitHubConnector skips tombstoning when tree response is truncated
    def truncated_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/acme/atlas/commits/main":
            return httpx.Response(200, json={"sha": "commit-trunc"})
        if path == "/repos/acme/atlas/git/trees/commit-trunc":
            return httpx.Response(
                200,
                json={
                    "truncated": True,
                    "tree": [
                        {"path": "README.md", "type": "blob", "sha": "blob-1", "size": 20},
                    ],
                },
            )
        if path == "/repos/acme/atlas/git/blobs/blob-1":
            return httpx.Response(
                200,
                json={"encoding": "base64", "content": base64.b64encode(b"# Hi").decode("ascii")},
            )
        return httpx.Response(404)

    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        "app.services.connectors.github.httpx.AsyncClient",
        lambda *a, **kw: orig_client(*a, transport=httpx.MockTransport(truncated_handler), **kw),
    )
    gh = GitHubConnector(config={"repo": "acme/atlas", "branch": "main"})
    import json

    prev_cursor = json.dumps(
        {
            "commit_sha": "commit-old",
            "blobs": {"README.md": "blob-1", "docs/kept.md": "blob-kept"},
        }
    )
    trunc_res = await gh.fetch_changes(cursor=prev_cursor)
    assert trunc_res.deleted_external_ids == []

    # 4. LocalFolderConnector skips tombstoning when max_files cap is hit
    allowed_root = tmp_path / "cap-root"
    allowed_root.mkdir()
    (allowed_root / "a.md").write_text("# A", encoding="utf-8")
    (allowed_root / "b.md").write_text("# B", encoding="utf-8")
    capped_conn = LocalFolderConnector(
        config={"path": str(allowed_root), "max_files": 1},
        allowed_roots_csv=str(allowed_root),
    )
    prev_local_cursor = json.dumps({"files": {"a.md": "sig-a", "c.md": "sig-c"}})
    capped_res = await capped_conn.fetch_changes(cursor=prev_local_cursor)
    assert capped_res.deleted_external_ids == []

    # 5. download_document falls back to store.get_async when using S3ObjectStore
    from unittest.mock import AsyncMock
    from uuid import uuid4

    fake_s3_client = _FakeS3Client()
    s3_store = S3ObjectStore(bucket="atlas-bucket", key_prefix="uploads", client=fake_s3_client)
    s3_key = await s3_store.put_async(source_name="report.pdf", content=b"%PDF-1.7-s3-bytes")
    fake_item = SimpleNamespace(
        id=uuid4(),
        bin_id=uuid4(),
        raw_text=None,
        storage_path=s3_key,
        source_name="report.pdf",
        media_type="application/pdf",
    )
    monkeypatch.setattr("app.api.v1.routes.documents.require_bin_access", AsyncMock())
    monkeypatch.setattr("app.api.v1.routes.documents.build_object_store", lambda _s: s3_store)
    fake_session = SimpleNamespace(scalar=AsyncMock(return_value=fake_item))
    fake_user = SimpleNamespace(id=uuid4())

    resp = await download_document(
        bin_id=fake_item.bin_id,
        item_id=fake_item.id,
        session=fake_session,  # type: ignore[arg-type]
        current_user=fake_user,  # type: ignore[arg-type]
    )
    assert resp.body == b"%PDF-1.7-s3-bytes"
    assert resp.media_type == "application/octet-stream"
    assert 'filename="report.pdf"' in resp.headers.get("content-disposition", "")
