from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from app.core.config import Settings
from app.core.pipeline_config import load_pipeline_config
from app.observability.costs import CostCalculator
from app.pipeline.state import ProviderMessage, ProviderRequest
from app.router.error_types import RouterErrorType
from app.router.llm_router import (
    AnthropicAdapter,
    GeminiAdapter,
    LLMRouter,
    OpenAICompatibleAdapter,
    RouterCallError,
)


def _patch_async_client(monkeypatch: pytest.MonkeyPatch, transport: httpx.MockTransport) -> None:
    orig_client = httpx.AsyncClient

    def _factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return orig_client(*args, **kwargs)

    monkeypatch.setattr("app.router.llm_router.httpx.AsyncClient", _factory)


@pytest.mark.asyncio
async def test_anthropic_adapter_generate_and_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append({"url": str(request.url), "headers": dict(request.headers), "body": body})
        if body.get("stream"):
            sse = "\n".join(
                [
                    'event: message_start',
                    'data: {"type":"message_start","message":{"usage":{"input_tokens":18}}}',
                    "",
                    'event: content_block_delta',
                    'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Hello "}}',
                    "",
                    'event: content_block_delta',
                    'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Claude!"}}',
                    "",
                    'event: message_delta',
                    'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":7}}',
                    "",
                ]
            )
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        return httpx.Response(
            200,
            json={
                "id": "msg_123",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": '{"grounded":true}'}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 25, "output_tokens": 10},
            },
        )

    _patch_async_client(monkeypatch, httpx.MockTransport(handler))
    adapter = AnthropicAdapter(api_key="sk-ant-test")

    req = ProviderRequest(
        provider="anthropic",
        model="claude-3-5-haiku-latest",
        node_name="hallucination_grader",
        messages=[
            ProviderMessage(role="system", content="You verify grounding."),
            ProviderMessage(role="user", content="Check claim."),
        ],
        timeout_ms=5000,
        response_format={"type": "json_object"},
    )
    res = await adapter.generate(req)
    assert res.content == '{"grounded":true}'
    assert res.usage == {"prompt_tokens": 25, "completion_tokens": 10, "total_tokens": 35}
    assert res.finish_reason == "end_turn"
    assert captured[0]["url"] == "https://api.anthropic.com/v1/messages"
    assert captured[0]["headers"]["anthropic-version"] == "2023-06-01"
    assert captured[0]["headers"]["x-api-key"] == "sk-ant-test"
    assert "You verify grounding." in captured[0]["body"]["system"]

    deltas: list[str] = []
    final_resp = None
    async for chunk in adapter.stream_generate(req):
        if chunk.delta_text:
            deltas.append(chunk.delta_text)
        if chunk.response is not None:
            final_resp = chunk.response
    assert "".join(deltas) == "Hello Claude!"
    assert final_resp is not None
    assert final_resp.usage == {"prompt_tokens": 18, "completion_tokens": 7, "total_tokens": 25}
    assert final_resp.finish_reason == "end_turn"


@pytest.mark.asyncio
async def test_anthropic_adapter_missing_key_raises_auth() -> None:
    adapter = AnthropicAdapter(api_key="")
    req = ProviderRequest(
        provider="anthropic",
        model="claude-3-5-haiku-latest",
        node_name="answer_generator",
        messages=[ProviderMessage(role="user", content="hi")],
        timeout_ms=1000,
    )
    with pytest.raises(RouterCallError) as exc_info:
        await adapter.generate(req)
    assert exc_info.value.error_type == RouterErrorType.AUTH


@pytest.mark.asyncio
async def test_gemini_adapter_generate_and_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append({"url": str(request.url), "headers": dict(request.headers), "body": body})
        if "streamGenerateContent" in str(request.url):
            sse = "\n".join(
                [
                    'data: {"candidates":[{"content":{"parts":[{"text":"Gemini "}],"role":"model"}}]}',
                    "",
                    'data: {"candidates":[{"content":{"parts":[{"text":"rocks!"}],"role":"model"},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":12,"candidatesTokenCount":6,"totalTokenCount":18}}',
                    "",
                ]
            )
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {"parts": [{"text": '{"decision":"single"}'}], "role": "model"},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 20,
                    "candidatesTokenCount": 8,
                    "totalTokenCount": 28,
                },
            },
        )

    _patch_async_client(monkeypatch, httpx.MockTransport(handler))
    adapter = GeminiAdapter(api_key="AIza-test-key")

    req = ProviderRequest(
        provider="gemini",
        model="gemini-2.5-flash",
        node_name="retrieval_decision",
        messages=[
            ProviderMessage(role="system", content="Classify retrieval."),
            ProviderMessage(role="user", content="What is pgvector?"),
        ],
        timeout_ms=5000,
        response_format={"type": "json_object"},
    )
    res = await adapter.generate(req)
    assert res.content == '{"decision":"single"}'
    assert res.usage == {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28}
    assert res.finish_reason == "STOP"
    assert captured[0]["url"].endswith("/models/gemini-2.5-flash:generateContent")
    assert captured[0]["headers"]["x-goog-api-key"] == "AIza-test-key"
    assert captured[0]["body"]["systemInstruction"]["parts"][0]["text"] == "Classify retrieval."
    assert captured[0]["body"]["generationConfig"]["responseMimeType"] == "application/json"

    deltas: list[str] = []
    final_resp = None
    async for chunk in adapter.stream_generate(req):
        if chunk.delta_text:
            deltas.append(chunk.delta_text)
        if chunk.response is not None:
            final_resp = chunk.response
    assert "".join(deltas) == "Gemini rocks!"
    assert final_resp is not None
    assert final_resp.usage == {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18}
    assert "alt=sse" in captured[1]["url"]


@pytest.mark.asyncio
async def test_keyless_openai_compatible_adapter_and_stream_options_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append({"headers": dict(request.headers), "body": body})
        if body.get("stream"):
            if "stream_options" in body:
                return httpx.Response(400, json={"error": {"message": "Unknown field: stream_options"}})
            sse = "\n".join(
                [
                    'data: {"choices":[{"delta":{"content":"Local "}}]}',
                    'data: {"choices":[{"delta":{"content":"vLLM"},"finish_reason":"stop"}]}',
                    "data: [DONE]",
                ]
            )
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            },
        )

    _patch_async_client(monkeypatch, httpx.MockTransport(handler))
    adapter = OpenAICompatibleAdapter(
        provider_name="openai_compatible",
        base_url="http://localhost:8001/v1",
        api_key="",
        require_api_key=False,
    )

    req = ProviderRequest(
        provider="openai_compatible",
        model="Qwen/Qwen2.5-7B-Instruct",
        node_name="answer_generator",
        messages=[ProviderMessage(role="user", content="Hello local model")],
        timeout_ms=5000,
    )
    res = await adapter.generate(req)
    assert res.content == "ok"
    assert "authorization" not in {k.lower() for k in calls[0]["headers"]}

    deltas: list[str] = []
    async for chunk in adapter.stream_generate(req):
        if chunk.delta_text:
            deltas.append(chunk.delta_text)
    assert "".join(deltas) == "Local vLLM"
    # Retried cleanly without stream_options
    assert "stream_options" in calls[1]["body"]
    assert "stream_options" not in calls[2]["body"]


def test_auto_detection_and_pricing_table() -> None:
    anth_settings = Settings(ANTHROPIC_API_KEY="sk-ant-123", OPENROUTER_API_KEY="", OPENAI_API_KEY="")
    anth_cfg = load_pipeline_config(anth_settings)
    assert anth_cfg.llm.nodes["answer_generator"].provider == "anthropic"
    assert anth_cfg.llm.nodes["answer_generator"].model == "claude-3-5-haiku-latest"

    gem_settings = Settings(GEMINI_API_KEY="AIza-123", OPENROUTER_API_KEY="", OPENAI_API_KEY="", ANTHROPIC_API_KEY="")
    gem_cfg = load_pipeline_config(gem_settings)
    assert gem_cfg.llm.nodes["answer_generator"].provider == "gemini"
    assert gem_cfg.llm.nodes["answer_generator"].model == "gemini-2.5-flash"

    vllm_settings = Settings(
        OPENAI_COMPATIBLE_BASE_URL="http://127.0.0.1:1234/v1",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="",
        ANTHROPIC_API_KEY="",
        GEMINI_API_KEY="",
    )
    vllm_cfg = load_pipeline_config(vllm_settings)
    assert vllm_cfg.llm.nodes["answer_generator"].provider == "openai_compatible"

    router = LLMRouter(settings=anth_settings, pipeline_config=anth_cfg)
    assert {"anthropic", "gemini", "openai_compatible", "openai", "openrouter", "cerebras", "ollama"}.issubset(
        router._adapters.keys()
    )

    calc = CostCalculator.from_config(anth_settings)
    anth_cost = calc.estimate_cost(
        provider="anthropic",
        model="claude-3-5-haiku-latest",
        tokens_in=1000,
        tokens_out=1000,
    )
    assert anth_cost == pytest.approx(0.0048)
    gem_cost = calc.estimate_cost(
        provider="gemini",
        model="gemini-2.5-flash",
        tokens_in=1000,
        tokens_out=1000,
    )
    assert gem_cost == pytest.approx(0.00075)


@pytest.mark.asyncio
async def test_anthropic_stream_error_event_raises_router_call_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.router.llm_router import RouterCallError

    def error_sse_handler(_request: httpx.Request) -> httpx.Response:
        sse = "\n".join(
            [
                'data: {"type":"message_start","message":{"usage":{"input_tokens":5}}}',
                'data: {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}',
            ]
        )
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    _patch_async_client(monkeypatch, httpx.MockTransport(error_sse_handler))
    adapter = AnthropicAdapter(api_key="sk-ant-test")
    req = ProviderRequest(
        provider="anthropic",
        model="claude-3-5-haiku-latest",
        node_name="answer_generator",
        messages=[ProviderMessage(role="user", content="Hi")],
        timeout_ms=5000,
    )
    with pytest.raises(RouterCallError, match="Overloaded") as exc_info:
        async for _chunk in adapter.stream_generate(req):
            pass
    assert exc_info.value.retryable is True
