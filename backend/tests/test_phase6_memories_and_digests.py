from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.v1.routes import digests as digest_routes
from app.api.v1.routes import memories as memory_routes
from app.auth.dependencies import get_current_user
from app.db.session import get_db_session
from app.main import create_app
from app.models.bin import Bin
from app.models.item import Item, ItemSourceType
from app.models.memory_and_digest import (
    DigestCadence,
    DigestRun,
    DigestRunStatus,
    DigestSchedule,
    MemoryKind,
    UserMemory,
)
from app.models.user import User
from app.services.digests import build_digest_markdown, find_due_digest_schedule_ids, run_digest
from app.services.memory_service import (
    contains_secret_like_content,
    extract_candidate_memories,
    recall_relevant_memories,
)
from app.worker.celery_app import celery_app


def test_memory_extraction_captures_preferences_and_blocks_secrets() -> None:
    candidates = extract_candidate_memories(
        user_message="Remember that our primary database is Postgres 17. Always include SQL examples."
    )
    assert len(candidates) == 2
    assert candidates[0][0] == MemoryKind.SEMANTIC
    assert "Postgres 17" in candidates[0][1]
    assert "SQL examples" in candidates[1][1]

    secret_candidates = extract_candidate_memories(
        user_message="Remember that my key is sk-live1234567890abcdef123456."
    )
    assert secret_candidates == []
    assert contains_secret_like_content("Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9") is True
    assert contains_secret_like_content("sk-proj-abc1234567890_XYZ987654321") is True
    assert contains_secret_like_content("sk-ant-api03-abcdef1234567890xyz") is True
    assert contains_secret_like_content("AKIAIOSFODNN7EXAMPLE") is True
    assert contains_secret_like_content("ghp_1234567890abcdef1234567890abcdef1234") is True


@pytest.mark.asyncio
async def test_recall_relevant_memories_ranks_by_query_overlap() -> None:
    user_id = uuid4()
    mem_sql = UserMemory(
        id=uuid4(),
        user_id=user_id,
        workspace_id=None,
        kind=MemoryKind.SEMANTIC,
        content="Our primary database is Postgres 17 with pgvector.",
        enabled=True,
    )
    mem_css = UserMemory(
        id=uuid4(),
        user_id=user_id,
        workspace_id=None,
        kind=MemoryKind.EPISODIC,
        content="Discussed CSS flexbox spacing yesterday.",
        enabled=True,
    )

    class FakeSession:
        async def scalars(self, _stmt):
            return [mem_css, mem_sql]

    recalled = await recall_relevant_memories(
        FakeSession(),  # type: ignore[arg-type]
        user_id=user_id,
        workspace_id=None,
        query="How should I tune Postgres pgvector indexes?",
        top_k=2,
    )
    assert len(recalled) == 2
    assert "Postgres 17" in recalled[0]


def test_memories_api_crud_and_secret_rejection() -> None:
    user = User(id=uuid4(), clerk_user_id="usr_mem_api", email="mem@example.com")
    stored: list[UserMemory] = []

    class FakeSession:
        def add(self, obj: object) -> None:
            if isinstance(obj, UserMemory):
                if obj.id is None:
                    obj.id = uuid4()
                stored.append(obj)

        async def commit(self) -> None:
            return None

        async def scalars(self, _stmt):
            return list(stored)

        async def scalar(self, _stmt):
            return stored[0] if stored else None

        async def delete(self, obj: object) -> None:
            if obj in stored:
                stored.remove(obj)  # type: ignore[arg-type]

    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: user

    async def override_db():
        yield FakeSession()

    app.dependency_overrides[get_db_session] = override_db

    with TestClient(app) as client:
        bad = client.post("/api/v1/memories", json={"content": "My token is srk_secret_1234567890"})
        assert bad.status_code == 400
        assert bad.json()["error"]["code"] == "memory_contains_secret"

        created = client.post(
            "/api/v1/memories",
            json={"kind": "semantic", "content": "Always answer concisely with bullet points."},
        )
        assert created.status_code == 201
        mem_id = created.json()["id"]

        patched = client.patch(f"/api/v1/memories/{mem_id}", json={"enabled": False})
        assert patched.status_code == 200
        assert patched.json()["enabled"] is False

        listed = client.get("/api/v1/memories")
        assert listed.status_code == 200
        assert len(listed.json()) == 1

        deleted = client.delete(f"/api/v1/memories/{mem_id}")
        assert deleted.status_code == 204


@pytest.mark.asyncio
async def test_run_digest_and_due_schedule_detection() -> None:
    user_id = uuid4()
    bin_id = uuid4()
    schedule_id = uuid4()
    now = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)

    target_bin = Bin(id=bin_id, user_id=user_id, title="Architecture", vector_namespace="ns_arch")
    schedule = DigestSchedule(
        id=schedule_id,
        workspace_id=None,
        bin_id=bin_id,
        created_by=user_id,
        name="Daily Architecture Digest",
        cadence=DigestCadence.DAILY,
        enabled=True,
        last_run_at=now - timedelta(days=2),
        last_run_status="succeeded",
    )
    schedule.bin = target_bin

    changed_item = Item(
        id=uuid4(),
        user_id=user_id,
        bin_id=bin_id,
        source_type=ItemSourceType.UPLOAD,
        source_name="pgvector_rfc.md",
        raw_text="Adopted HNSW cosine index with GIN tsvector hybrid search.",
        current_version=2,
        change_note="Added reranker section",
        updated_at=now - timedelta(hours=3),
    )

    runs: list[DigestRun] = []

    class FakeDigestSession:
        def add(self, obj: object) -> None:
            if isinstance(obj, DigestRun):
                if obj.id is None:
                    obj.id = uuid4()
                runs.append(obj)

        async def flush(self) -> None:
            return None

        async def commit(self) -> None:
            return None

        async def scalar(self, stmt):
            if "FROM digest_schedules" in str(stmt):
                return schedule
            return None

        async def scalars(self, stmt):
            sql = str(stmt)
            if "FROM bins" in sql:
                return [target_bin]
            if "FROM items" in sql:
                return [changed_item]
            if "FROM digest_schedules" in sql:
                return [schedule]
            return []

    due = await find_due_digest_schedule_ids(FakeDigestSession(), now=now)  # type: ignore[arg-type]
    assert due == [schedule_id]

    result = await run_digest(FakeDigestSession(), schedule_id=schedule_id, trigger="scheduled", now=now)  # type: ignore[arg-type]
    assert result.status == DigestRunStatus.SUCCEEDED
    assert result.items_covered == 1
    assert "pgvector_rfc.md" in result.summary_markdown
    assert len(result.citations_json) == 1
    assert result.citations_json[0]["version"] == 2
    assert schedule.last_run_status == "succeeded"


@pytest.mark.asyncio
async def test_run_digest_uses_document_chunks_and_llm_synthesis() -> None:
    from types import SimpleNamespace
    from app.models.document_chunk import DocumentChunk

    user_id = uuid4()
    bin_id = uuid4()
    schedule_id = uuid4()
    pdf_item_id = uuid4()
    now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)

    target_bin = Bin(id=bin_id, user_id=user_id, title="Engineering", vector_namespace="ns_eng")
    schedule = DigestSchedule(
        id=schedule_id,
        workspace_id=None,
        bin_id=bin_id,
        created_by=user_id,
        name="Weekly PDF Brief",
        cadence=DigestCadence.WEEKLY,
        enabled=True,
        last_run_at=None,
        last_run_status=None,
    )
    schedule.bin = target_bin
    pdf_item = Item(
        id=pdf_item_id,
        user_id=user_id,
        bin_id=bin_id,
        source_type=ItemSourceType.UPLOAD,
        source_name="q4_architecture.pdf",
        raw_text=None,  # Uploaded PDFs have raw_text=None
        current_version=3,
        updated_at=now - timedelta(hours=2),
    )
    pdf_chunk = DocumentChunk(
        id=f"{pdf_item_id}:0",
        namespace="ns_eng",
        bin_id=bin_id,
        item_id=pdf_item_id,
        chunk_index=0,
        chunk_text="Migrated search layer to Postgres pgvector HNSW with Reciprocal Rank Fusion.",
        embedding=[0.1, 0.2],
        metadata_json={},
    )

    class _FakeSession:
        def add(self, obj: object) -> None:
            if isinstance(obj, DigestRun) and obj.id is None:
                obj.id = uuid4()

        async def flush(self) -> None:
            return None

        async def commit(self) -> None:
            return None

        async def scalar(self, stmt):
            if "FROM digest_schedules" in str(stmt):
                return schedule
            return None

        async def scalars(self, stmt):
            sql = str(stmt)
            if "FROM bins" in sql:
                return [target_bin]
            if "FROM items" in sql:
                return [pdf_item]
            if "FROM document_chunks" in sql:
                return [pdf_chunk]
            return []

    class _FakeLLMRouter:
        def __init__(self) -> None:
            self.seen_prompt = ""

        async def call_node(self, *, node_name, messages, timeout_ms=None):
            self.seen_prompt = messages[-1].content
            return SimpleNamespace(
                content="## Executive Summary\nAdopted pgvector HNSW + RRF [1].\n\n## Key Changes by Topic\n- Search migration [1].\n\n## Action Items & Highlights\n- Benchmark recall."
            )

    fake_router = _FakeLLMRouter()
    run = await run_digest(
        _FakeSession(),  # type: ignore[arg-type]
        schedule_id=schedule_id,
        trigger="manual",
        now=now,
        llm_router=fake_router,
    )
    assert run.status == DigestRunStatus.SUCCEEDED
    assert "Migrated search layer to Postgres pgvector HNSW" in fake_router.seen_prompt
    assert "## Executive Summary" in run.summary_markdown
    assert "## Referenced Documents" in run.summary_markdown
    assert "q4_architecture.pdf" in run.summary_markdown


@pytest.mark.asyncio
async def test_memory_semantic_embedding_recall_ranks_by_cosine_similarity() -> None:
    from app.services.memory_service import recall_relevant_memories

    user_id = uuid4()
    # Two memories with zero lexical overlap with query "container orchestration":
    # mem_k8s has embedding aligned with query; mem_cooking is orthogonal.
    mem_cooking = UserMemory(
        id=uuid4(),
        user_id=user_id,
        workspace_id=None,
        kind=MemoryKind.EPISODIC,
        content="Prefer dark roast espresso in the morning",
        enabled=True,
        embedding=[0.0, 1.0, 0.0],
    )
    mem_k8s = UserMemory(
        id=uuid4(),
        user_id=user_id,
        workspace_id=None,
        kind=MemoryKind.EPISODIC,
        content="We run production workloads on EKS clusters",
        enabled=True,
        embedding=[1.0, 0.0, 0.0],
    )

    class _FakeMemSession:
        async def scalars(self, _stmt):
            return [mem_cooking, mem_k8s]

    class _FakeEmbedder:
        async def embed(self, _texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0, 0.0]]

    recalled = await recall_relevant_memories(
        _FakeMemSession(),  # type: ignore[arg-type]
        user_id=user_id,
        workspace_id=None,
        query="container orchestration",
        top_k=1,
        embedding_provider=_FakeEmbedder(),
    )
    assert recalled == ["[Session Note] We run production workloads on EKS clusters"]


def test_digests_api_trigger_conflict_and_markdown_export(monkeypatch) -> None:
    user = User(id=uuid4(), clerk_user_id="usr_digest_api", email="digest@example.com")
    sched_id = uuid4()
    run_id = uuid4()
    schedule = DigestSchedule(
        id=sched_id,
        workspace_id=None,
        bin_id=None,
        created_by=user.id,
        name="Weekly Engineering Digest",
        cadence=DigestCadence.WEEKLY,
        enabled=True,
        last_run_status=None,
    )
    schedule.bin = None
    run = DigestRun(
        id=run_id,
        schedule_id=sched_id,
        status=DigestRunStatus.SUCCEEDED,
        trigger="manual",
        items_covered=1,
        summary_markdown="# Weekly Engineering Digest\n\n- **runbook.md** (`v2`)",
        citations_json=[{"item_name": "runbook.md", "version": 2}],
    )
    run.schedule = schedule

    dispatched: list[str] = []

    async def fake_dispatch(*, schedule_id, **_kwargs):
        dispatched.append(str(schedule_id))

    monkeypatch.setattr(digest_routes, "dispatch_digest_run", fake_dispatch)

    class FakeSession:
        def add(self, obj: object) -> None:
            if isinstance(obj, DigestRun) and obj.id is None:
                obj.id = uuid4()

        async def flush(self) -> None:
            return None

        async def commit(self) -> None:
            return None

        async def scalar(self, stmt):
            sql = str(stmt)
            if "FROM digest_runs" in sql:
                return run
            return schedule

        async def scalars(self, stmt):
            if "FROM digest_runs" in str(stmt):
                return [run]
            return [schedule]

    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: user

    async def override_db():
        yield FakeSession()

    app.dependency_overrides[get_db_session] = override_db

    with TestClient(app) as client:
        # Trigger manual run -> 202
        trig = client.post(f"/api/v1/digests/schedules/{sched_id}/run")
        assert trig.status_code == 202
        assert len(dispatched) == 1

        # Second trigger while queued -> 409 conflict
        conflict = client.post(f"/api/v1/digests/schedules/{sched_id}/run")
        assert conflict.status_code == 409

        # Export Markdown attachment
        exported = client.get(f"/api/v1/digests/runs/{run_id}/export")
        assert exported.status_code == 200
        assert "text/markdown" in exported.headers["content-type"]
        assert "attachment;" in exported.headers["content-disposition"]
        assert "runbook.md" in exported.text


def test_celery_phase6_routes_and_beat_schedule() -> None:
    routes = celery_app.conf.task_routes
    assert routes["app.worker.tasks.run_digest_task"] == {"queue": "digests"}
    assert routes["app.worker.tasks.schedule_due_digests"] == {"queue": "digests"}
    assert routes["app.worker.tasks.extract_turn_memories_task"] == {"queue": "default"}
    assert "schedule-due-digests" in celery_app.conf.beat_schedule


def test_stale_digest_schedule_recovers_after_timeout() -> None:
    from app.services.digests import is_schedule_in_flight

    now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
    fresh = SimpleNamespace(last_run_status="running", updated_at=now - timedelta(minutes=5))
    stale = SimpleNamespace(last_run_status="running", updated_at=now - timedelta(minutes=45))
    assert is_schedule_in_flight(fresh, now=now) is True  # type: ignore[arg-type]
    assert is_schedule_in_flight(stale, now=now) is False  # type: ignore[arg-type]

