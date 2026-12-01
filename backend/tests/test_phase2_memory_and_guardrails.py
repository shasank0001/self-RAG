from __future__ import annotations

from uuid import uuid4

import pytest

from app.core.pipeline_config import SelfRagConfig
from app.pipeline.graph import (
    build_graph_runtime,
    invoke_knowledge_search,
    run_self_rag_graph,
)
from app.pipeline.memory import build_in_memory_layer, memory_namespace
from app.pipeline.state import ProviderMessage, ProviderTraceEntry, SelectedBin
from app.router.llm_router import RouterCallResult
from app.services.ingestion.vector_index import InMemoryVectorIndex


class _RecordingRouter:
    def __init__(self, outputs: dict[str, str], *, cost_per_call: float = 0.0) -> None:
        self._outputs = outputs
        self._cost_per_call = cost_per_call
        self.calls: list[tuple[str, list[ProviderMessage]]] = []

    async def call_node(self, *, node_name: str, messages: list[ProviderMessage], **_kwargs) -> RouterCallResult:
        self.calls.append((node_name, messages))
        return RouterCallResult(
            provider="fake",
            model="fake-v1",
            content=self._outputs.get(node_name, "ok"),
            raw_payload={},
            trace=[
                ProviderTraceEntry(
                    node_name=node_name,
                    provider="fake",
                    model="fake-v1",
                    attempt=1,
                    success=True,
                    duration_ms=1.0,
                    estimated_cost_usd=self._cost_per_call,
                )
            ],
        )


@pytest.mark.asyncio
async def test_memory_layer_isolates_namespaces_by_workspace_and_user() -> None:
    layer = build_in_memory_layer()
    ws_a = uuid4()
    ws_b = uuid4()
    user_id = uuid4()

    assert memory_namespace(workspace_id=None, user_id=user_id, kind="semantic") == ("personal", str(user_id), "semantic")
    assert memory_namespace(workspace_id=ws_a, user_id=user_id, kind="episodic") == (str(ws_a), str(user_id), "episodic")

    await layer.put_memory(
        workspace_id=ws_a,
        user_id=user_id,
        kind="semantic",
        key="pref-1",
        content="Prefers concise bulleted engineering summaries.",
    )
    await layer.put_memory(
        workspace_id=ws_b,
        user_id=user_id,
        kind="semantic",
        key="pref-2",
        content="Workspace B secret preference.",
    )

    recalled_a = await layer.recall_memories(workspace_id=ws_a, user_id=user_id, query="summaries")
    assert recalled_a == ["Prefers concise bulleted engineering summaries."]


@pytest.mark.asyncio
async def test_graph_passes_conversation_history_memory_and_checkpoints_thread() -> None:
    layer = build_in_memory_layer()
    router = _RecordingRouter(outputs={"answer_generator": "Follow-up answer with history."})
    runtime = build_graph_runtime(
        pipeline_config=SelfRagConfig(),
        router=router,
        vector_index=InMemoryVectorIndex(),
        checkpointer=layer.checkpointer,
        store=layer.store,
    )

    thread_id = uuid4()
    result = await run_self_rag_graph(
        runtime=runtime,
        user_query="What about step two?",
        selected_bins=[],
        conversation_history=[
            ProviderMessage(role="user", content="Explain the failover plan."),
            ProviderMessage(role="assistant", content="Step one drains traffic; step two promotes the replica."),
        ],
        memory_context=["User is on the platform infrastructure team."],
        thread_id=thread_id,
    )

    assert result.state.final_answer == "Follow-up answer with history."
    assert result.state.step_count == 1
    assert len(router.calls) == 1
    _, sent_messages = router.calls[0]
    assert "platform infrastructure team" in sent_messages[0].content
    assert any("Explain the failover plan." in msg.content for msg in sent_messages)
    assert sent_messages[-1].content == "What about step two?"


@pytest.mark.asyncio
async def test_graph_enforces_max_steps_and_cost_guardrails() -> None:
    router = _RecordingRouter(
        outputs={
            "retrieval_decision": '{"decision":"skip","reason":"parametric"}',
            "answer_generator": "should not run",
        },
        cost_per_call=0.05,
    )
    runtime = build_graph_runtime(
        pipeline_config=SelfRagConfig(),
        router=router,
        vector_index=InMemoryVectorIndex(),
    )
    selected = SelectedBin(
        id=uuid4(),
        title="Eng",
        vector_namespace="ns-eng",
        embedding_provider="deterministic",
        embedding_model="det",
        embedding_dimensions=8,
    )

    step_limited = await run_self_rag_graph(
        runtime=runtime,
        user_query="hello",
        selected_bins=[selected],
        max_steps=1,
    )
    assert step_limited.state.error is not None
    assert step_limited.state.error.code == "max_steps_exceeded"

    cost_limited = await run_self_rag_graph(
        runtime=runtime,
        user_query="hello",
        selected_bins=[selected],
        max_steps=10,
        max_estimated_cost_usd=0.01,
    )
    assert cost_limited.state.error is not None
    assert cost_limited.state.error.code == "cost_budget_exceeded"


@pytest.mark.asyncio
async def test_invoke_knowledge_search_returns_structured_tool_payload() -> None:
    router = _RecordingRouter(outputs={"answer_generator": "Parametric tool response"})
    runtime = build_graph_runtime(
        pipeline_config=SelfRagConfig(),
        router=router,
        vector_index=InMemoryVectorIndex(),
    )
    output = await invoke_knowledge_search(runtime=runtime, query="What is RRF?", selected_bins=[])
    assert output["answer"] == "Parametric tool response"
    assert output["retrieval_mode"] == "parametric"
    assert output["error"] is None
