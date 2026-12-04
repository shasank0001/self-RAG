from __future__ import annotations

import io
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from app.api.v1.routes.chat import StreamEvent, _load_resume_events
from app.core.config import Settings
from app.core.pipeline_config import get_pipeline_config
from app.models.item import ItemSourceType
from app.pipeline.nodes.answer_generator import answer_generator_node
from app.pipeline.nodes.relevance_grader import relevance_grader_node
from app.pipeline.prompts.registry import PromptRegistry
from app.pipeline.state import GraphState, NodeOutcome, ProviderMessage, ProviderResponse, RetrievedDocument
from app.router.error_types import RouterErrorType
from app.router.llm_router import LLMRouter, RouterCallError, RouterCallResult
from app.services.ingestion.chunking import build_chunks
from app.services.ingestion.embeddings import OpenAIEmbeddingProvider
from app.services.ingestion.errors import ExternalDependencyError
from app.services.ingestion.parsers import DocxParser, ParsePayload


@pytest.mark.asyncio
async def test_openai_embedding_429_is_retriable(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeResponse:
        status_code = 429
        text = "rate limited"

    class _FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            return _FakeResponse()

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: _FakeClient())
    provider = OpenAIEmbeddingProvider(
        model_name="text-embedding-3-small",
        provider_name="openai",
        api_key="sk-test",
    )
    with pytest.raises(ExternalDependencyError) as exc_info:
        await provider.embed(["hello world"])
    assert exc_info.value.retriable is True


def test_chunking_caps_oversized_code_blocks() -> None:
    huge_code = "```python\n" + ("x = 1234567890\n" * 1500) + "```"
    chunks = build_chunks(
        text=huge_code,
        item_id=uuid4(),
        bin_id=uuid4(),
        source_name="big.md",
        source_type=ItemSourceType.TEXT,
        content_hash="abc",
        settings=Settings(CHUNK_SIZE=1000, CHUNK_OVERLAP=100),
    )
    assert len(chunks) > 1
    assert all(len(c.text) <= 2000 for c in chunks)


def test_docx_parser_extracts_headings_and_tables() -> None:
    from docx import Document

    doc = Document()
    doc.add_heading("Architecture Overview", level=1)
    doc.add_paragraph("Intro paragraph.")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Component"
    table.cell(0, 1).text = "Backend"
    table.cell(1, 0).text = "Vector DB"
    table.cell(1, 1).text = "pgvector"
    buf = io.BytesIO()
    doc.save(buf)

    parsed = DocxParser().parse(
        ParsePayload(
            source_name="spec.docx",
            source_type=ItemSourceType.UPLOAD,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            raw_text=None,
            file_bytes=buf.getvalue(),
        )
    )
    assert "# Architecture Overview" in parsed.normalized_text
    assert "| Component | Backend |" in parsed.normalized_text
    assert "| Vector DB | pgvector |" in parsed.normalized_text
    assert parsed.metadata["table_count"] == 1


@pytest.mark.asyncio
async def test_relevance_grader_batches_in_one_call_and_fixes_threshold_math() -> None:
    calls = 0

    class _BatchedRouter:
        async def call_node(self, *, node_name, messages, response_format=None, **kwargs):
            nonlocal calls
            calls += 1
            assert response_format == {"type": "json_object"}
            # 2 exact 1.0 hits + 6 noisy 0.05 chunks -> average is 0.2875 < 0.5,
            # but we HAVE strong relevant docs so we must GENERATE (not rewrite!).
            grades = [
                {"index": 0, "relevant": True, "score": 1.0, "reason": "exact match"},
                {"index": 1, "relevant": True, "score": 0.95, "reason": "exact match"},
                *[{"index": i, "relevant": False, "score": 0.05, "reason": "noise"} for i in range(2, 8)],
            ]
            import json

            return RouterCallResult(
                provider="openrouter",
                model="test",
                content=json.dumps({"grades": grades}),
                raw_payload={},
                trace=[],
            )

    bin_id = uuid4()
    docs = [
        RetrievedDocument(
            chunk_id=f"c-{i}",
            chunk_text=f"Chunk {i}",
            item_name="doc.md",
            bin_id=bin_id,
            bin_title="Docs",
            score=0.5,
        )
        for i in range(8)
    ]
    state = GraphState(user_query="How does HNSW work?", retrieved_documents=docs)
    result = await relevance_grader_node(
        state,
        router=_BatchedRouter(),  # type: ignore[arg-type]
        prompt_registry=PromptRegistry(pipeline_config=get_pipeline_config()),
        pipeline_config=get_pipeline_config(),
    )

    assert calls == 1
    assert result["next_step"] == NodeOutcome.GENERATE
    assert [d.chunk_id for d in result["relevant_documents"]] == ["c-0", "c-1"]


@pytest.mark.asyncio
async def test_answer_generator_uses_original_user_query_not_rewritten_query() -> None:
    captured_messages: list[ProviderMessage] = []

    class _CaptureRouter:
        async def call_node(self, *, node_name, messages, timeout_ms=None, **kwargs):
            captured_messages.extend(messages)
            return RouterCallResult(
                provider="openrouter",
                model="test",
                content="Answer in 3 bullet points.",
                raw_payload={},
                trace=[],
            )

    bin_id = uuid4()
    state = GraphState(
        user_query="Explain pgvector HNSW in 3 bullet points",
        rewritten_query="pgvector hnsw cosine_ops index configuration",
        relevant_documents=[
            RetrievedDocument(
                chunk_id="c-1",
                chunk_text="pgvector HNSW uses vector_cosine_ops.",
                item_name="db.md",
                bin_id=bin_id,
                bin_title="Docs",
                score=0.9,
            )
        ],
    )
    await answer_generator_node(
        state,
        router=_CaptureRouter(),  # type: ignore[arg-type]
        prompt_registry=PromptRegistry(pipeline_config=get_pipeline_config()),
    )
    assert captured_messages[-1].content == "Explain pgvector HNSW in 3 bullet points"


@pytest.mark.asyncio
async def test_llm_router_fails_over_to_second_provider_on_402_auth_error() -> None:
    class _AuthFailAdapter:
        async def generate(self, request):
            raise RouterCallError(
                error_type=RouterErrorType.AUTH,
                message="Insufficient credits",
                retryable=False,
                status_code=402,
            )

    class _OkAdapter:
        async def generate(self, request):
            return ProviderResponse(provider="openai", model="gpt-4o-mini", content="fallback ok")

    cfg = get_pipeline_config().model_copy(deep=True)
    cfg.llm.fallback_chain = ["openrouter", "openai"]
    cfg.llm.fallback_models["openai"] = "gpt-4o-mini"
    router = LLMRouter(
        settings=Settings(),
        pipeline_config=cfg,
        adapters={"openrouter": _AuthFailAdapter(), "openai": _OkAdapter()},  # type: ignore[dict-item]
    )
    result = await router.call_node(
        node_name="answer_generator",
        messages=[ProviderMessage(role="user", content="hi")],
    )
    assert result.provider == "openai"
    assert result.content == "fallback ok"


@pytest.mark.asyncio
async def test_sse_resume_works_after_draft_reset_drops_earlier_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.v1.routes import chat as chat_routes

    msg_id = uuid4()
    session_id = uuid4()
    user = SimpleNamespace(id=uuid4())

    # Simulate tokens :2, :3, :4 dropped by draft_reset at :5, followed by :6 and :7.
    persisted_events = [
        StreamEvent(id=f"{msg_id}:1", event="thinking", data={"step": "retrieval"}, ts="2026-12-04T00:00:00Z"),
        StreamEvent(id=f"{msg_id}:5", event="draft_reset", data={"attempt": 2}, ts="2026-12-04T00:00:01Z"),
        StreamEvent(id=f"{msg_id}:6", event="token", data={"text": "Clean answer"}, ts="2026-12-04T00:00:02Z"),
        StreamEvent(id=f"{msg_id}:7", event="done", data={"content": "Clean answer"}, ts="2026-12-04T00:00:03Z"),
    ]
    fake_msg = SimpleNamespace(
        id=msg_id,
        session_id=session_id,
        user_id=user.id,
        bin_ids_used=[],
        updated_at=datetime.now(UTC),
        provider_metadata={"stream": {"status": "completed", "events": [e.model_dump(mode="json") for e in persisted_events]}},
    )

    class _FakeResult:
        def scalar_one_or_none(self):
            return fake_msg

    class _FakeSession:
        async def execute(self, *args, **kwargs):
            return _FakeResult()

        async def commit(self):
            return None

    async def _fake_owner(*args, **kwargs):
        return SimpleNamespace(id=session_id, workspace_id=None)

    monkeypatch.setattr(chat_routes, "require_session_owner", _fake_owner)

    # Resuming from :5 (after draft_reset) used to fail with cursor_invalid because 5 > len(events)=4!
    resumed = await _load_resume_events(
        _FakeSession(),  # type: ignore[arg-type]
        current_user=user,  # type: ignore[arg-type]
        session_id=session_id,
        cursor=f"{msg_id}:5",
    )
    assert [e.id for e in resumed] == [f"{msg_id}:6", f"{msg_id}:7"]
