from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI, UploadFile
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.dependencies.security import BodySizeLimitMiddleware
from app.api.v1.routes import bins, chat
from app.core.config import Settings
from app.core.pipeline_config import get_pipeline_config
from app.models.bin import Bin
from app.models.chat_message import ChatMessage
from app.models.chat_session import ChatSession
from app.models.ingestion_job import IngestionJob, IngestionStatus
from app.models.item import Item, ItemSourceType
from app.models.user import User
from app.pipeline.nodes.retrieval import retrieval_node
from app.pipeline.nodes.query_rewriter import query_rewriter_node
from app.pipeline.prompts.registry import PromptRegistry
from app.pipeline.state import GraphState, SelectedBin
from app.router.embedding_router import EmbeddingRouter
from app.services.ingestion import service
from app.services.ingestion.embeddings import DeterministicEmbeddingProvider
from app.services.ingestion.errors import ExternalDependencyError
from app.services.ingestion.vector_index import InMemoryVectorIndex, VectorPayload


@pytest_asyncio.fixture
async def database():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to an isolated, migrated Postgres database")
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        user = User(clerk_user_id=f"review-{uuid4()}", is_active=True)
        session.add(user)
        await session.flush()
        record = Bin(user_id=user.id, title="Review", vector_namespace=str(uuid4()),
                     embedding_provider="deterministic", embedding_model="review-model", embedding_dimensions=3)
        session.add(record)
        await session.commit()
    try:
        yield factory, user, record
    finally:
        await chat.shutdown_chat_streams()
        async with factory() as session:
            await session.execute(delete(User).where(User.id == user.id))
            await session.commit()
        await engine.dispose()


async def make_job(session, user, record, **overrides):
    item = Item(user_id=user.id, bin_id=record.id, source_type=ItemSourceType.TEXT,
                source_name="leave.txt", raw_text="The annual leave allowance is 25 days.")
    session.add(item)
    await session.flush()
    values = dict(user_id=user.id, bin_id=record.id, item_id=item.id, source_name=item.source_name,
                  status=IngestionStatus.RUNNING, attempt_count=1, max_attempts=3,
                  started_at=datetime.now(UTC), queued_at=datetime.now(UTC), next_attempt_at=datetime.now(UTC))
    job = IngestionJob(**{**values, **overrides})
    session.add(job)
    await session.commit()
    return job


@pytest.mark.asyncio
async def test_real_ingestion_retrieves_source_text_using_bin_configuration(database):
    factory, user, record = database
    index = InMemoryVectorIndex()
    settings = Settings(EMBEDDING_PROVIDER="openrouter", EMBEDDING_MODEL="wrong-model", EMBEDDING_DIMENSIONS=1536)
    async with factory() as session:
        job = await make_job(session, user, record)
        await service.process_running_job(session, job_id=job.id, settings=settings, vector_index=index)
        item = await session.get(Item, job.item_id)
        assert (item.embedding_provider, item.embedding_model, item.embedding_dimensions) == ("deterministic", "review-model", 3)
    selected = SelectedBin(id=record.id, title=record.title, vector_namespace=record.vector_namespace,
                           embedding_provider="deterministic", embedding_model="review-model", embedding_dimensions=3)
    result = await retrieval_node(GraphState(user_query="annual leave", selected_bins=[selected]),
                                  vector_index=index, embedding_router=EmbeddingRouter(settings=settings),
                                  pipeline_config=get_pipeline_config())
    assert len(result["retrieved_documents"]) == 1
    assert "25 days" in result["retrieved_documents"][0].chunk_text


@pytest.mark.asyncio
async def test_wrong_embedding_dimensions_are_rejected_before_upsert(database):
    factory, user, record = database
    index = InMemoryVectorIndex()
    async with factory() as session:
        job = await make_job(session, user, record)
        with pytest.raises(ExternalDependencyError, match="expected 3"):
            await service.process_running_job(session, job_id=job.id, vector_index=index,
                                              embedding_provider=DeterministicEmbeddingProvider("wrong", 2))
    assert await index.query(namespace=record.vector_namespace, vector=[1, 1, 1], top_k=5) == []


@pytest.mark.asyncio
async def test_recovery_skips_locked_and_fresh_jobs_and_bounds_retries(database):
    factory, user, record = database
    stale = datetime.now(UTC) - timedelta(minutes=10)
    async with factory() as session:
        abandoned = await make_job(session, user, record, started_at=stale)
        locked = await make_job(session, user, record, started_at=stale)
        fresh = await make_job(session, user, record)
        exhausted = await make_job(session, user, record, started_at=stale, attempt_count=3)
    async with factory() as owner, factory() as recovery:
        await owner.execute(select(IngestionJob).where(IngestionJob.id == locked.id).with_for_update())
        assert await service.recover_abandoned_jobs(recovery) >= 2
        assert (await recovery.get(IngestionJob, abandoned.id)).status == IngestionStatus.QUEUED
        assert (await recovery.get(IngestionJob, exhausted.id)).status == IngestionStatus.FAILED
        assert (await recovery.get(IngestionJob, fresh.id)).status == IngestionStatus.RUNNING
        assert (await recovery.get(IngestionJob, locked.id)).status == IngestionStatus.RUNNING
        await recovery.rollback()
        await owner.rollback()
        assert await service.recover_abandoned_jobs(recovery) >= 1


@pytest.mark.asyncio
async def test_delete_purges_external_resources_and_only_then_deletes_rows(database, monkeypatch, tmp_path):
    factory, user, record = database
    path = tmp_path / "source.txt"
    path.write_text("private source")
    index = InMemoryVectorIndex()
    await index.upsert(namespace=record.vector_namespace, vectors=[VectorPayload(id="chunk", values=[1], metadata={})])
    monkeypatch.setattr(bins, "build_vector_index", lambda _: index)
    async with factory() as session:
        session.add(Item(user_id=user.id, bin_id=record.id, source_type=ItemSourceType.UPLOAD,
                         source_name="source.txt", storage_path=str(path)))
        await session.commit()
        await bins.delete_bin(record.id, session=session, current_user=user)
    assert not path.exists()
    assert await index.query(namespace=record.vector_namespace, vector=[1], top_k=5) == []
    async with factory() as session:
        assert await session.get(Bin, record.id) is None


@pytest.mark.asyncio
async def test_cleanup_failure_keeps_bin_retryable(database, monkeypatch):
    factory, user, record = database
    class FailingIndex:
        async def delete_namespace(self, **kwargs):
            raise ExternalDependencyError(stage="delete", message="unavailable")
    monkeypatch.setattr(bins, "build_vector_index", lambda _: FailingIndex())
    async with factory() as session:
        with pytest.raises(ExternalDependencyError):
            await bins.delete_bin(record.id, session=session, current_user=user)
        await session.rollback()
        assert await session.get(Bin, record.id) is not None


@pytest.mark.asyncio
async def test_delete_serializes_with_inflight_ingestion(database, monkeypatch):
    factory, user, record = database
    index = InMemoryVectorIndex()
    entered, release = asyncio.Event(), asyncio.Event()
    class SlowEmbedder:
        model_name = "review-model"
        async def embed(self, texts):
            entered.set()
            await release.wait()
            return [[1.0, 0.0, 0.0] for _ in texts]
    monkeypatch.setattr(bins, "build_vector_index", lambda _: index)
    async with factory() as seed:
        job = await make_job(seed, user, record)
    async with factory() as processing, factory() as deleting:
        task = asyncio.create_task(service.process_running_job(processing, job_id=job.id, vector_index=index, embedding_provider=SlowEmbedder()))
        await asyncio.wait_for(entered.wait(), 2)
        deletion = asyncio.create_task(bins.delete_bin(record.id, session=deleting, current_user=user))
        await asyncio.sleep(0.02)
        assert not deletion.done()
        release.set()
        await task
        await deletion
    assert await index.query(namespace=record.vector_namespace, vector=[1, 0, 0], top_k=5) == []


@pytest.mark.asyncio
async def test_live_stream_persists_before_exposing_cursor_and_survives_disconnect(database, monkeypatch):
    factory, user, record = database
    async with factory() as session:
        thread = ChatSession(user_id=user.id, title="Review", initial_bin_ids=[], last_active_bin_ids=[])
        session.add(thread)
        await session.commit()
    release = asyncio.Event()
    async def graph(**kwargs):
        yield "tasks", {"id": "task", "name": "answer_generator", "input": {}}
        await release.wait()
        yield "values", GraphState(user_query="hello", final_answer="hello back").model_dump(mode="json")
    monkeypatch.setattr(chat, "SessionLocal", factory)
    monkeypatch.setattr(chat, "stream_self_rag_graph", graph)
    monkeypatch.setattr(chat, "get_settings", lambda: SimpleNamespace(chat_stream_heartbeat_interval_ms=10))
    response = await chat.create_chat_turn(thread.id, chat.ChatTurnRequest(message="hello"), current_user=user, session=None, last_event_id=None)
    while True:
        first = await anext(response.body_iterator)
        if "event: thinking" in first:
            break
    cursor = json.loads(first.split("data: ")[1])["id"]
    async with factory() as session:
        stored = await session.get(ChatMessage, UUID(cursor.split(":")[0]))
        assert stored.provider_metadata["stream"]["events"][0]["id"] == cursor
    await response.body_iterator.aclose()
    resumed = await chat.create_chat_turn(thread.id, chat.ChatTurnRequest(cursor=cursor), current_user=user, session=None, last_event_id=None)
    assert "event: heartbeat" in await asyncio.wait_for(anext(resumed.body_iterator), 1)
    release.set()
    frames = "".join([part async for part in resumed.body_iterator])
    assert "event: done" in frames
    async with factory() as session:
        messages = list((await session.execute(select(ChatMessage).where(ChatMessage.session_id == thread.id))).scalars())
        assert len(messages) == 2
        assistant = next(message for message in messages if message.role.value == "assistant")
        assert assistant.content == "hello back"
        assert assistant.provider_metadata["stream"]["status"] == "completed"


@pytest.mark.asyncio
async def test_stale_stream_becomes_a_replayable_terminal_error(database):
    factory, user, _ = database
    async with factory() as session:
        thread = ChatSession(user_id=user.id, title="Interrupted", initial_bin_ids=[], last_active_bin_ids=[])
        session.add(thread)
        await session.flush()
        message = ChatMessage(id=uuid4(), session_id=thread.id, user_id=user.id, role="assistant", content="",
                              bin_ids_used=[], citations=[], prompt_versions={},
                              provider_metadata={"stream": {"status": "running", "events": []}},
                              updated_at=datetime.now(UTC) - timedelta(minutes=3))
        session.add(message)
        await session.commit()
        events = await chat._load_resume_events(session, current_user=user, session_id=thread.id, cursor=f"{message.id}:0")
        assert events[-1].event == "error"
        assert events[-1].data["code"] == "stream_interrupted"
        assert message.provider_metadata["stream"]["status"] == "failed"


@pytest.mark.asyncio
async def test_reindex_rebuilds_existing_sources_without_duplicating_items(database, monkeypatch):
    from scripts import reindex_items
    factory, user, record = database
    index = InMemoryVectorIndex()
    async with factory() as session:
        job = await make_job(session, user, record)
        await service.process_running_job(session, job_id=job.id, vector_index=index)
    monkeypatch.setattr(reindex_items, "SessionLocal", factory)
    assert await reindex_items.reindex(record.id) == 1
    async with factory() as session:
        result = await session.execute(select(IngestionJob).where(IngestionJob.bin_id == record.id, IngestionJob.status == IngestionStatus.QUEUED))
        queued = result.scalar_one()
        assert queued.item_id == job.item_id
        queued.status = IngestionStatus.RUNNING
        await session.commit()
        await service.process_running_job(session, job_id=queued.id, vector_index=index)
        assert (await session.get(Item, job.item_id)).last_ingested_at is not None
    matches = await index.query(namespace=record.vector_namespace, vector=[1, 1, 1], top_k=5)
    assert len(matches) == 1
    assert "25 days" in matches[0].metadata["chunk_text"]


@pytest.mark.asyncio
async def test_last_allowed_rewrite_is_searched():
    config = get_pipeline_config().model_copy(deep=True)
    config.pipeline.rewrite_max_attempts = 1
    class Router:
        async def call_node(self, **kwargs):
            return SimpleNamespace(content='{"rewritten_query":"better query"}', trace=[])
    result = await query_rewriter_node(GraphState(user_query="query"), router=Router(),
                                       prompt_registry=PromptRegistry(pipeline_config=config), pipeline_config=config)
    assert result["next_step"].value == "retrieve"
    assert result["rewritten_query"] == "better query"


def test_upload_limit_is_independent_of_json_limit():
    app = FastAPI()
    app.add_middleware(BodySizeLimitMiddleware, settings=Settings())
    @app.post("/api/v1/bins/demo/items/upload")
    async def upload(file: UploadFile):
        return {"size": len(await file.read())}
    @app.post("/json")
    async def json_endpoint(payload: dict):
        return payload
    with TestClient(app) as client:
        data = b"x" * (3 * 1024 * 1024)
        assert client.post("/api/v1/bins/demo/items/upload", files={"file": ("test.txt", data)}).json() == {"size": len(data)}
        assert client.post("/json", json={"text": data.decode()}).status_code == 413
        assert client.post("/api/v1/bins/demo/items/upload", files={"file": ("test.txt", b"x" * (16 * 1024 * 1024))}).status_code == 413


@pytest.mark.asyncio
async def test_chunked_body_is_rejected_without_consuming_the_rest():
    reads = 0
    sent = []
    async def receive():
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": b"x" * 20, "more_body": True}
    async def send(message):
        sent.append(message)
    async def downstream(scope, receive, send):
        raise AssertionError("Oversized body reached downstream application")
    middleware = BodySizeLimitMiddleware(downstream, settings=Settings(REQUEST_BODY_LIMIT_BYTES=32))
    await middleware({"type": "http", "method": "POST", "path": "/json", "headers": []}, receive, send)
    assert reads == 2
    assert sent[0]["status"] == 413
