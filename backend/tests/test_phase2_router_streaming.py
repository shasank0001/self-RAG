from __future__ import annotations

import json
import pytest

from app.core.pipeline_config import LLMConfig, LLMNodeConfig, SelfRagConfig
from app.pipeline.state import ProviderMessage, ProviderRequest, ProviderResponse, ToolDefinition
from app.router.error_types import RouterErrorType
from app.router.llm_router import (
    LLMRouter,
    OpenAICompatibleAdapter,
    ProviderStreamChunk,
    RouterCallError,
)


@pytest.mark.asyncio
async def test_openai_adapter_serializes_tools_and_parses_tool_calls(monkeypatch) -> None:
    captured_payload: dict[str, object] = {}

    class FakeResponse:
        status_code = 200
        text = "{}"

        @staticmethod
        def json() -> dict[str, object]:
            return {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_abc",
                                    "type": "function",
                                    "function": {
                                        "name": "search_bins",
                                        "arguments": json.dumps({"query": "deploy checklist", "top_k": 5}),
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 12},
            }

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, _url: str, json: dict[str, object], headers: dict[str, str]):
            captured_payload.update(json)
            return FakeResponse()

    monkeypatch.setattr("app.router.llm_router.httpx.AsyncClient", lambda timeout: FakeClient())

    adapter = OpenAICompatibleAdapter(
        provider_name="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api_key="test-key",
    )
    response = await adapter.generate(
        ProviderRequest(
            provider="openrouter",
            model="openai/gpt-5.4-mini",
            node_name="agent_planner",
            messages=[ProviderMessage(role="user", content="Find our deploy checklist")],
            timeout_ms=5000,
            tools=[
                ToolDefinition(
                    name="search_bins",
                    description="Search workspace knowledge bins",
                    parameters={"type": "object", "properties": {"query": {"type": "string"}}},
                )
            ],
            tool_choice="auto",
        )
    )

    assert "tools" in captured_payload
    assert captured_payload["tool_choice"] == "auto"
    assert response.finish_reason == "tool_calls"
    assert len(response.tool_calls) == 1
    assert response.tool_calls[0].id == "call_abc"
    assert response.tool_calls[0].name == "search_bins"
    assert response.tool_calls[0].arguments == {"query": "deploy checklist", "top_k": 5}


@pytest.mark.asyncio
async def test_openai_adapter_streams_sse_tokens_and_usage(monkeypatch) -> None:
    sse_lines = [
        'data: {"choices":[{"delta":{"content":"Hello "}}]}',
        'data: {"choices":[{"delta":{"content":"world!"}}]}',
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":4}}',
        "data: [DONE]",
    ]

    class FakeStreamResponse:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def aiter_lines(self):
            for line in sse_lines:
                yield line

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def stream(self, _method: str, _url: str, json: dict[str, object], headers: dict[str, str]):
            assert json["stream"] is True
            return FakeStreamResponse()

    monkeypatch.setattr("app.router.llm_router.httpx.AsyncClient", lambda timeout: FakeClient())

    adapter = OpenAICompatibleAdapter(
        provider_name="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api_key="test-key",
    )

    tokens: list[str] = []
    final_response: ProviderResponse | None = None
    async for chunk in adapter.stream_generate(
        ProviderRequest(
            provider="openrouter",
            model="openai/gpt-5.4-mini",
            node_name="answer_generator",
            messages=[ProviderMessage(role="user", content="Say hi")],
            timeout_ms=5000,
            stream=True,
        )
    ):
        if chunk.delta_text:
            tokens.append(chunk.delta_text)
        if chunk.response is not None:
            final_response = chunk.response

    assert tokens == ["Hello ", "world!"]
    assert final_response is not None
    assert final_response.content == "Hello world!"
    assert final_response.finish_reason == "stop"
    assert final_response.usage["prompt_tokens"] == 10
    assert final_response.usage["completion_tokens"] == 4


@pytest.mark.asyncio
async def test_router_stream_node_falls_back_before_first_token() -> None:
    class FailingStreamAdapter:
        async def generate(self, request: ProviderRequest) -> ProviderResponse:
            raise RouterCallError(error_type=RouterErrorType.TIMEOUT, message="boom", retryable=True)

        async def stream_generate(self, request: ProviderRequest):
            raise RouterCallError(error_type=RouterErrorType.TIMEOUT, message="primary timeout", retryable=True)
            yield  # pragma: no cover

    class WorkingStreamAdapter:
        async def generate(self, request: ProviderRequest) -> ProviderResponse:
            return ProviderResponse(provider=request.provider, model=request.model, content="fallback answer")

        async def stream_generate(self, request: ProviderRequest):
            yield ProviderStreamChunk(delta_text="fallback ")
            yield ProviderStreamChunk(delta_text="answer")
            yield ProviderStreamChunk(
                response=ProviderResponse(
                    provider=request.provider,
                    model=request.model,
                    content="fallback answer",
                    usage={"prompt_tokens": 5, "completion_tokens": 2},
                )
            )

    config = SelfRagConfig(
        llm=LLMConfig(
            fallback_chain=["primary", "backup"],
            fallback_models={"primary": "m1", "backup": "m2"},
            nodes={
                "retrieval_decision": LLMNodeConfig(provider="primary", model="m1"),
                "relevance_grader": LLMNodeConfig(provider="primary", model="m1"),
                "query_rewriter": LLMNodeConfig(provider="primary", model="m1"),
                "answer_generator": LLMNodeConfig(provider="primary", model="m1"),
                "hallucination_grader": LLMNodeConfig(provider="primary", model="m1"),
            },
        )
    )
    router = LLMRouter(
        pipeline_config=config,
        adapters={"primary": FailingStreamAdapter(), "backup": WorkingStreamAdapter()},
    )

    deltas: list[str] = []
    final = None
    async for event in router.stream_node(
        node_name="custom_agent_node",
        messages=[ProviderMessage(role="user", content="hello")],
    ):
        if event.kind == "token":
            deltas.append(event.text)
        elif event.kind == "final":
            final = event.result

    assert deltas == ["fallback ", "answer"]
    assert final is not None
    assert final.provider == "backup"
    assert final.content == "fallback answer"
    assert len(final.trace) >= 2
