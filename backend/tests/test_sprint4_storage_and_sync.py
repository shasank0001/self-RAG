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
