from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.v1.routes import documents as document_routes
from app.core.config import Settings
from app.db.session import get_db_session
from app.main import create_app
from app.models.bin import Bin
from app.models.document_chunk import DocumentChunk
from app.models.ingestion_job import IngestionJob, IngestionStatus
from app.models.item import Item, ItemSourceType
from app.models.item_version import ItemVersion
from app.models.user import User
from app.pipeline.nodes.answer_generator import _build_citations
from app.pipeline.state import RetrievedDocument
from app.services import documents as document_service
from app.services.ingestion.errors import ExternalDependencyError
from app.services.ingestion.vector_index import InMemoryVectorIndex, VectorPayload


class _FakeScalars:
    def __init__(self, items: list[object]) -> None:
        self._items = items

    def __iter__(self):
        return iter(self._items)


class _LifecycleSession:
    def __init__(
        self,
        *,
        item: Item | None = None,
        job: IngestionJob | None = None,
        chunks: list[DocumentChunk] | None = None,
        versions: list[ItemVersion] | None = None,
    ) -> None:
        self.item = item
        self.job = job
        self.chunks = chunks or []
        self.versions = versions or []
        self.added: list[object] = []
        self.deleted: list[object] = []
        self.committed = False

    async def execute(self, _stmt):
        return SimpleNamespace(scalar_one_or_none=lambda: self.item)

    async def scalar(self, stmt):
        sql = str(stmt)
        if "FROM items" in sql:
            return self.item
        if "FROM ingestion_jobs" in sql:
            return self.job
        return None

    async def scalars(self, stmt):
        sql = str(stmt)
        if "FROM document_chunks" in sql:
            return _FakeScalars(self.chunks)
        if "FROM item_versions" in sql:
            if sql.startswith("SELECT item_versions.storage_path"):
                return _FakeScalars([v.storage_path for v in self.versions if v.storage_path])
            return _FakeScalars(self.versions)
        return _FakeScalars([])

    def add(self, obj: object) -> None:
        if isinstance(obj, IngestionJob) and obj.id is None:
            obj.id = uuid4()
        self.added.append(obj)

    async def delete(self, obj: object) -> None:
        self.deleted.append(obj)

    async def commit(self) -> None:
        self.committed = True

    async def refresh(self, _obj: object) -> None:
        return None


def _make_client(user: User, fake_session: _LifecycleSession) -> TestClient:
    app = create_app()

    async def override_db():
        yield fake_session

    async def override_user() -> User:
        return user

    app.dependency_overrides[get_db_session] = override_db
    app.dependency_overrides[document_routes.get_current_user] = override_user
    return TestClient(app)


@pytest.mark.asyncio
async def test_get_document_preview_returns_indexed_chunks_and_version_history() -> None:
    bin_id = uuid4()
    item_id = uuid4()
    user_id = uuid4()
    now = datetime.now(UTC)

    item = Item(
        id=item_id,
        user_id=user_id,
        bin_id=bin_id,
        source_type=ItemSourceType.UPLOAD,
        source_name="runbook.md",
        media_type="text/plain",
        chunk_count=2,
        current_version=2,
        change_note="Updated failover checklist",
        created_at=now,
        updated_at=now,
    )
    job = IngestionJob(
        id=uuid4(),
        user_id=user_id,
        bin_id=bin_id,
        item_id=item_id,
        source_name="runbook.md",
        status=IngestionStatus.SUCCEEDED,
        attempt_count=1,
        max_attempts=3,
        queued_at=now,
        next_attempt_at=now,
    )
    chunks = [
        DocumentChunk(id="c1", namespace="ns", item_id=item_id, chunk_index=0, chunk_text="Step 1: drain traffic.", embedding=[0.1]),
        DocumentChunk(id="c2", namespace="ns", item_id=item_id, chunk_index=1, chunk_text="Step 2: promote replica.", embedding=[0.2]),
    ]
    versions = [
        ItemVersion(
            id=uuid4(),
            item_id=item_id,
            version_number=2,
            uploaded_by=user_id,
            source_name="runbook.md",
            chunk_count=2,
            change_note="Updated failover checklist",
            status="ready",
            created_at=now,
        ),
        ItemVersion(
            id=uuid4(),
            item_id=item_id,
            version_number=1,
            uploaded_by=user_id,
            source_name="runbook.md",
            chunk_count=1,
            status="superseded",
            created_at=now,
        ),
    ]
    session = _LifecycleSession(item=item, job=job, chunks=chunks, versions=versions)

    preview = await document_service.get_document_preview(
        session,
        bin_id=bin_id,
        item_id=item_id,
        chunk_id="c2",
    )

    assert preview["name"] == "runbook.md"
    assert preview["version"] == 2
    assert preview["highlighted_chunk_id"] == "c2"
    assert [chunk["chunk_id"] for chunk in preview["chunks"]] == ["c1", "c2"]
    assert [version["version_number"] for version in preview["versions"]] == [2, 1]


@pytest.mark.asyncio
async def test_replace_document_upload_increments_version_and_queues_reingestion(monkeypatch, tmp_path) -> None:
    bin_id = uuid4()
    item_id = uuid4()
    user = User(id=uuid4(), clerk_user_id="user-replace", email="dev@example.com")
    now = datetime.now(UTC)
    item = Item(
        id=item_id,
        user_id=user.id,
        bin_id=bin_id,
        source_type=ItemSourceType.UPLOAD,
        source_name="design_v1.txt",
        media_type="text/plain",
        storage_path=str(tmp_path / "old.txt"),
        content_hash="old-hash",
        chunk_count=3,
        current_version=1,
        created_at=now,
        updated_at=now,
    )
    bin_record = Bin(
        id=bin_id,
        user_id=user.id,
        workspace_id=None,
        title="Engineering",
        vector_namespace="bin-eng",
    )
    session = _LifecycleSession(item=item)

    async def fake_access(*_args, **_kwargs):
        return bin_record

    monkeypatch.setattr(document_service, "require_bin_access", fake_access)
    settings = Settings(INGESTION_STORAGE_DIR=str(tmp_path / "uploads"))

    queued = await document_service.replace_document_upload(
        session,
        user=user,
        bin_id=bin_id,
        item_id=item_id,
        source_name="design_v2.txt",
        content_type="text/plain",
        content=b"Updated design doc v2",
        change_note="Added pgvector section",
        settings=settings,
    )

    assert queued.item.current_version == 2
    assert queued.item.source_name == "design_v2.txt"
    assert queued.item.change_note == "Added pgvector section"
    assert queued.item.content_hash is None
    assert queued.job.status == IngestionStatus.QUEUED
    assert any(isinstance(obj, ItemVersion) and obj.version_number == 2 for obj in session.added)
    assert session.committed is True


@pytest.mark.asyncio
async def test_delete_document_purges_vectors_files_and_row(monkeypatch, tmp_path) -> None:
    bin_id = uuid4()
    item_id = uuid4()
    user = User(id=uuid4(), clerk_user_id="user-delete", email="dev@example.com")
    v1_file = tmp_path / "v1.txt"
    v2_file = tmp_path / "v2.txt"
    v1_file.write_text("v1")
    v2_file.write_text("v2")

    item = Item(
        id=item_id,
        user_id=user.id,
        bin_id=bin_id,
        source_type=ItemSourceType.UPLOAD,
        source_name="guide.txt",
        storage_path=str(v2_file),
        current_version=2,
    )
    versions = [
        ItemVersion(id=uuid4(), item_id=item_id, version_number=1, source_name="guide.txt", storage_path=str(v1_file), status="superseded"),
        ItemVersion(id=uuid4(), item_id=item_id, version_number=2, source_name="guide.txt", storage_path=str(v2_file), status="ready"),
    ]
    bin_record = Bin(id=bin_id, user_id=user.id, workspace_id=None, title="Docs", vector_namespace="ns-docs")
    index = InMemoryVectorIndex()
    await index.upsert(
        namespace="ns-docs",
        vectors=[VectorPayload(id="c1", values=[1.0, 0.0], metadata={"item_id": str(item_id)})],
    )
    session = _LifecycleSession(item=item, versions=versions)

    async def fake_access(*_args, **_kwargs):
        return bin_record

    monkeypatch.setattr(document_service, "require_bin_access", fake_access)
    monkeypatch.setattr(document_service, "build_vector_index", lambda _settings: index)

    await document_service.delete_document(
        session,
        user=user,
        bin_id=bin_id,
        item_id=item_id,
        settings=Settings(INGESTION_STORAGE_DIR=str(tmp_path)),
    )

    assert await index.query(namespace="ns-docs", vector=[1.0, 0.0], top_k=5) == []
    assert not v1_file.exists()
    assert not v2_file.exists()
    assert item in session.deleted
    assert session.committed is True


@pytest.mark.asyncio
async def test_delete_document_keeps_row_when_vector_cleanup_fails(monkeypatch, tmp_path) -> None:
    bin_id = uuid4()
    item_id = uuid4()
    user = User(id=uuid4(), clerk_user_id="user-delete-fail")
    stored = tmp_path / "keep.txt"
    stored.write_text("keep")
    item = Item(id=item_id, user_id=user.id, bin_id=bin_id, source_type=ItemSourceType.UPLOAD, source_name="keep.txt", storage_path=str(stored))
    bin_record = Bin(id=bin_id, user_id=user.id, workspace_id=None, title="Docs", vector_namespace="ns-docs")
    session = _LifecycleSession(item=item)

    class FailingIndex:
        async def delete_by_item_id(self, **_kwargs):
            raise ExternalDependencyError(stage="delete", message="vector store unavailable")

    async def fake_access(*_args, **_kwargs):
        return bin_record

    monkeypatch.setattr(document_service, "require_bin_access", fake_access)
    monkeypatch.setattr(document_service, "build_vector_index", lambda _settings: FailingIndex())

    with pytest.raises(ExternalDependencyError):
        await document_service.delete_document(
        session,
        user=user,
        bin_id=bin_id,
        item_id=item_id,
        settings=Settings(INGESTION_STORAGE_DIR=str(tmp_path)),
    )

    assert stored.exists()
    assert session.deleted == []
    assert session.committed is False


def test_replace_route_returns_202_and_version(monkeypatch) -> None:
    bin_id = uuid4()
    item_id = uuid4()
    job_id = uuid4()
    user = User(id=uuid4(), clerk_user_id="user-route", email="route@example.com")
    session = _LifecycleSession()

    async def fake_replace(*_args, **_kwargs):
        return SimpleNamespace(
            item=SimpleNamespace(id=item_id, current_version=2),
            job=SimpleNamespace(
                id=job_id,
                bin_id=bin_id,
                status=IngestionStatus.QUEUED,
                attempt_count=0,
                max_attempts=3,
            ),
        )

    async def fake_dispatch(_job_id: UUID) -> bool:
        return True

    monkeypatch.setattr(document_routes, "replace_document_upload", fake_replace)
    monkeypatch.setattr(document_routes, "dispatch_ingestion_job", fake_dispatch)

    with _make_client(user, session) as client:
        response = client.post(
            f"/api/v1/bins/{bin_id}/documents/{item_id}/replace",
            files={"file": ("v2.txt", b"hello v2", "text/plain")},
            data={"change_note": "Second edition"},
        )

    assert response.status_code == 202
    body = response.json()
    assert body["version"] == 2
    assert body["item_id"] == str(item_id)
    assert body["job_id"] == str(job_id)


def test_citations_include_bin_item_and_version_provenance() -> None:
    bin_id = uuid4()
    item_id = uuid4()
    doc = RetrievedDocument(
        chunk_id="chunk-42",
        chunk_text="Always verify migrations before deploying.",
        item_id=item_id,
        item_name="deploy.md",
        bin_id=bin_id,
        bin_title="Engineering",
        score=0.88,
        metadata={"version": 3},
    )

    citations = _build_citations([doc], relevance_scores={"chunk-42": 0.95})
    assert len(citations) == 1
    assert citations[0].bin_id == bin_id
    assert citations[0].item_id == item_id
    assert citations[0].version == 3
    assert citations[0].score == 0.95
