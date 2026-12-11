from __future__ import annotations

from uuid import uuid4

import pytest

from app.api.middleware.rate_limit import RateLimitMiddleware, normalize_rate_limit_path
from app.core.pipeline_config import get_pipeline_config
from app.mcp.server import _is_allowed_mcp_origin
from app.pipeline.graph import _build_compiled_graph, build_graph_runtime
from app.pipeline.nodes.answer_generator import answer_generator_node
from app.pipeline.nodes.retrieval import _contextualize_retrieval_query
from app.pipeline.prompts.registry import PromptRegistry
from app.pipeline.state import GraphState, ProviderMessage, RetrievedDocument
from app.router.llm_router import RouterCallResult


def test_rate_limit_normalizes_uuid_and_numeric_path_ids() -> None:
    id1 = uuid4()
    id2 = uuid4()
    assert normalize_rate_limit_path(f"/api/v1/bins/{id1}/items/42") == "/api/v1/bins/:id/items/:id"
    assert normalize_rate_limit_path(f"/api/v1/bins/{id1}") == normalize_rate_limit_path(f"/api/v1/bins/{id2}")

    from app.api.middleware.rate_limit import parse_trusted_proxy_networks

    scope_a = {
        "type": "http",
        "path": f"/api/v1/bins/{id1}",
        "client": ("10.0.0.1", 1234),
        "headers": [(b"x-forwarded-for", b"203.0.113.5, 10.0.0.1")],
    }
    scope_b = {
        "type": "http",
        "path": f"/api/v1/bins/{id2}",
        "client": ("10.0.0.2", 5678),
        "headers": [(b"x-forwarded-for", b"203.0.113.5")],
    }
    # Without trusted proxies configured, X-Forwarded-For must be ignored.
    assert RateLimitMiddleware._client_key_from_scope(scope_a) == "10.0.0.1:/api/v1/bins/:id"
    assert RateLimitMiddleware._client_key_from_scope(scope_b) == "10.0.0.2:/api/v1/bins/:id"

    # With trusted proxy CIDR configured, X-Forwarded-For is honored.
    trusted = parse_trusted_proxy_networks("10.0.0.0/24")
    assert RateLimitMiddleware._client_key_from_scope(scope_a, trusted) == "203.0.113.5:/api/v1/bins/:id"
    assert RateLimitMiddleware._client_key_from_scope(scope_a, trusted) == RateLimitMiddleware._client_key_from_scope(
        scope_b, trusted
    )


def test_mcp_origin_validation_blocks_unknown_cross_origin_and_allows_cli_and_localhost() -> None:
    assert _is_allowed_mcp_origin(None) is True
    assert _is_allowed_mcp_origin("http://localhost:5173") is True
    assert _is_allowed_mcp_origin("http://127.0.0.1:8000") is True
    assert _is_allowed_mcp_origin("https://evil.attacker.example") is False


def test_compiled_graph_is_cached_per_runtime_and_streaming_mode() -> None:
    runtime = build_graph_runtime()
    g1 = _build_compiled_graph(runtime, enable_token_streaming=False)
    g2 = _build_compiled_graph(runtime, enable_token_streaming=False)
    g3 = _build_compiled_graph(runtime, enable_token_streaming=True)
    g4 = _build_compiled_graph(runtime, enable_token_streaming=True)

    assert g1 is g2
    assert g3 is g4
    assert g1 is not g3


def test_retrieval_contextualizes_short_followup_queries() -> None:
    state = GraphState(
        user_query="What about the second one?",
        conversation_history=[
            ProviderMessage(role="user", content="Compare pgvector HNSW and IVFFlat indexes"),
            ProviderMessage(role="assistant", content="HNSW has faster recall; IVFFlat uses less RAM."),
        ],
    )
    enriched = _contextualize_retrieval_query(state)
    assert "Compare pgvector HNSW and IVFFlat indexes" in enriched
    assert "What about the second one?" in enriched


@pytest.mark.asyncio
async def test_answer_generator_isolates_external_agent_context_from_user_memory() -> None:
    captured_system = ""

    class _CaptureRouter:
        async def call_node(self, *, node_name, messages, timeout_ms=None, **kwargs):
            nonlocal captured_system
            captured_system = messages[0].content
            return RouterCallResult(
                provider="openrouter",
                model="test",
                content="Grounded answer.",
                raw_payload={},
                trace=[],
            )

    bin_id = uuid4()
    state = GraphState(
        user_query="Summarize status",
        memory_context=[
            "[Preference/Fact] User prefers concise bullet points",
            "[External Agent: StatusBot] All systems green",
        ],
        relevant_documents=[
            RetrievedDocument(
                chunk_id="c-1",
                chunk_text="Service health is 99.99%.",
                item_name="status.md",
                bin_id=bin_id,
                bin_title="Ops",
                score=0.95,
            )
        ],
    )
    await answer_generator_node(
        state,
        router=_CaptureRouter(),  # type: ignore[arg-type]
        prompt_registry=PromptRegistry(pipeline_config=get_pipeline_config()),
    )
    assert "<user_memory>" in captured_system
    assert "User prefers concise bullet points" in captured_system
    assert "<external_agent_context>" in captured_system
    assert "All systems green" in captured_system
