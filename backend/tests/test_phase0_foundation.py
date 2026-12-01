from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.api.middleware.rate_limit import RateLimitMiddleware
from app.core.config import Settings
from app.observability.metrics import MetricsRegistry
from app.services.ingestion.vector_index import (
    InMemoryVectorIndex,
    PgVectorIndex,
    PineconeVectorIndex,
    VectorPayload,
    build_vector_index,
)
from app.services.ingestion.worker import (
    dispatch_ingestion_job,
    inprocess_worker_enabled,
    use_celery_worker,
)
from app.services.storage import LocalObjectStore
from app.worker.celery_app import celery_app


def test_build_vector_index_defaults_to_pgvector() -> None:
    default_index = build_vector_index(Settings())
    assert isinstance(default_index, PgVectorIndex)
    assert isinstance(build_vector_index(Settings(VECTOR_INDEX_BACKEND="memory")), InMemoryVectorIndex)
    assert isinstance(build_vector_index(Settings(VECTOR_INDEX_BACKEND="pinecone")), PineconeVectorIndex)


@pytest.mark.asyncio
async def test_in_memory_vector_index_supports_metadata_filter() -> None:
    index = InMemoryVectorIndex()
    await index.upsert(
        namespace="ns-filter",
        vectors=[
            VectorPayload(id="a", values=[1.0, 0.0], metadata={"source_type": "upload", "item_id": str(uuid4())}),
            VectorPayload(id="b", values=[0.95, 0.05], metadata={"source_type": "text", "item_id": str(uuid4())}),
        ],
    )
    matches = await index.query(
        namespace="ns-filter",
        vector=[1.0, 0.0],
        top_k=5,
        metadata_filter={"source_type": "text"},
    )
    assert [m.id for m in matches] == ["b"]


@pytest.mark.asyncio
async def test_pgvector_index_executes_upsert_query_and_delete() -> None:
    executed: list[object] = []

    class FakeResult:
        def all(self):
            return [SimpleNamespace(id="chunk-1", score=0.91, metadata_json={"chunk_text": "hello"})]

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def execute(self, stmt):
            executed.append(stmt)
            return FakeResult()

        async def commit(self):
            return None

    index = PgVectorIndex(session_factory=lambda: FakeSession())
    item_id = uuid4()
    await index.upsert(
        namespace="bin-1",
        vectors=[
            VectorPayload(
                id="chunk-1",
                values=[0.2, 0.8],
                metadata={"item_id": str(item_id), "bin_id": str(uuid4()), "chunk_index": 0, "chunk_text": "hello"},
            )
        ],
    )
    matches = await index.query(namespace="bin-1", vector=[0.2, 0.8], top_k=3, metadata_filter={"chunk_index": 0})
    await index.delete_by_item_id(namespace="bin-1", item_id=item_id)
    await index.delete_namespace(namespace="bin-1")

    assert len(executed) == 4
    assert len(matches) == 1
    assert matches[0].id == "chunk-1"
    assert matches[0].score == pytest.approx(0.91)
    assert matches[0].metadata["chunk_text"] == "hello"


def test_prometheus_metrics_registry_bounded_histograms_and_counters() -> None:
    registry = MetricsRegistry()
    registry.inc("selfrag_phase0_requests_total", provider="openrouter")
    for latency in (5.0, 42.0, 1200.0):
        registry.observe("selfrag_phase0_latency_ms", latency, stage="retrieve")

    rendered = registry.render_prometheus()
    assert 'selfrag_phase0_requests_total{provider="openrouter"} 1.0' in rendered
    assert 'selfrag_phase0_latency_ms_count{stage="retrieve"} 3.0' in rendered
    assert 'selfrag_phase0_latency_ms_sum{stage="retrieve"} 1247.0' in rendered


@pytest.mark.asyncio
async def test_rate_limiter_evicts_buckets_to_stay_bounded() -> None:
    settings = Settings(
        RATE_LIMIT_ENABLED=True,
        RATE_LIMIT_RPS=100.0,
        RATE_LIMIT_BURST=10,
        RATE_LIMIT_MAX_BUCKETS=100,
        REDIS_URL="",
    )
    middleware = RateLimitMiddleware(app=None, settings=settings)

    for idx in range(250):
        allowed, _ = await middleware._allow(f"10.0.0.{idx}:/api/v1/chat")
        assert allowed is True

    assert len(middleware._buckets) <= 100


def test_local_object_store_blocks_path_traversal(tmp_path) -> None:
    store = LocalObjectStore(str(tmp_path / "uploads"))
    stored = store.put(source_name="spec.txt", content=b"hello world")
    assert store.get(stored) == b"hello world"
    assert store.resolve_local_path(stored) is not None

    outside = tmp_path / "secret.txt"
    outside.write_text("do not leak")
    assert store.resolve_local_path(str(outside)) is None

    store.delete(stored)
    assert store.resolve_local_path(stored) is None


@pytest.mark.asyncio
async def test_worker_mode_and_celery_dispatch(monkeypatch) -> None:
    assert use_celery_worker(Settings(INGESTION_WORKER_MODE="auto", REDIS_URL="", CELERY_BROKER_URL="")) is False
    assert inprocess_worker_enabled(Settings(INGESTION_WORKER_MODE="auto", REDIS_URL="", CELERY_BROKER_URL="")) is True

    celery_settings = Settings(INGESTION_WORKER_MODE="auto", REDIS_URL="redis://localhost:6379/0")
    assert use_celery_worker(celery_settings) is True
    assert inprocess_worker_enabled(celery_settings) is False

    dispatched: list[str] = []
    from app.worker import tasks

    monkeypatch.setattr(tasks.process_ingestion_job, "delay", lambda job_id: dispatched.append(job_id))
    job_id = uuid4()
    assert await dispatch_ingestion_job(job_id, settings=celery_settings) is True
    assert dispatched == [str(job_id)]
    assert "app.worker.tasks.process_ingestion_job" in celery_app.tasks
    assert "app.worker.tasks.recover_abandoned_ingestion_jobs" in celery_app.tasks
