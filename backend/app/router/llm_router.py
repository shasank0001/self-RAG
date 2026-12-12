from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from app.api.middleware.request_context import bind_request_context, update_request_context
from app.core.config import Settings, get_settings
from app.core.http_client import managed_http_client
from app.core.pipeline_config import LLMNodeConfig, SelfRagConfig, get_pipeline_config, load_pipeline_config
from app.core.tracing import start_span
from app.observability.costs import extract_usage_from_payload, get_cost_calculator
from app.observability.events import LogEvent
from app.observability.metrics import get_metrics_registry
from app.pipeline.state import (
    ProviderMessage,
    ProviderRequest,
    ProviderResponse,
    ProviderTraceEntry,
    ToolCall,
    ToolDefinition,
)
from app.router.error_types import RouterErrorType

logger = logging.getLogger(__name__)
metrics = get_metrics_registry()


class RouterCallError(Exception):
    def __init__(
        self,
        *,
        error_type: RouterErrorType,
        message: str,
        retryable: bool,
        status_code: int | None = None,
        trace: list[ProviderTraceEntry] | None = None,
    ) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.message = message
        self.retryable = retryable
        self.status_code = status_code
        self.trace = trace or []


@dataclass(slots=True)
class RouterCallResult:
    provider: str
    model: str
    content: str
    raw_payload: dict[str, Any]
    trace: list[ProviderTraceEntry]
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str | None = None


@dataclass(slots=True)
class ProviderStreamChunk:
    delta_text: str = ""
    response: ProviderResponse | None = None


@dataclass(slots=True)
class RouterStreamEvent:
    kind: Literal["token", "final"]
    text: str = ""
    result: RouterCallResult | None = None


class ProviderAdapter(Protocol):
    async def generate(self, request: ProviderRequest) -> ProviderResponse:
        ...


class _OpenAIMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    role: str
    content: str | list[dict[str, Any] | str] | None = None
    tool_calls: list[dict[str, Any]] | None = None


class _OpenAIChoice(BaseModel):
    model_config = ConfigDict(extra="ignore")

    message: _OpenAIMessage
    finish_reason: str | None = None


class _OpenAIResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    choices: list[_OpenAIChoice]
    usage: dict[str, Any] | None = None


class _OllamaMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    role: str
    content: str = ""
    tool_calls: list[dict[str, Any]] | None = None


class _OllamaResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    message: _OllamaMessage
    prompt_eval_count: int | None = None
    eval_count: int | None = None
    done_reason: str | None = None


def _normalize_message_content(content: object) -> str:
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    if isinstance(content, list):
        text_parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                text_parts.append(item)
                continue
            if not isinstance(item, dict):
                continue
            text = item.get("text")
            if isinstance(text, str):
                text_parts.append(text)
                continue
            nested_content = item.get("content")
            if isinstance(nested_content, str):
                text_parts.append(nested_content)
        return "".join(text_parts)
    raise TypeError("Unsupported assistant message content")


def _parse_tool_arguments(raw_args: object) -> dict[str, Any] | str:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        trimmed = raw_args.strip()
        if not trimmed:
            return {}
        try:
            parsed = json.loads(trimmed)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
        return raw_args
    return {}


def _parse_openai_tool_calls(raw_calls: list[dict[str, Any]] | None) -> list[ToolCall]:
    if not raw_calls:
        return []
    parsed: list[ToolCall] = []
    for index, call in enumerate(raw_calls):
        if not isinstance(call, dict):
            continue
        fn = call.get("function")
        if isinstance(fn, dict):
            name = str(fn.get("name") or "")
            args = _parse_tool_arguments(fn.get("arguments"))
        else:
            name = str(call.get("name") or "")
            args = _parse_tool_arguments(call.get("arguments"))
        if not name:
            continue
        call_id = str(call.get("id") or f"call_{index}")
        parsed.append(ToolCall(id=call_id, name=name, arguments=args))
    return parsed


def _serialize_openai_message(item: ProviderMessage) -> dict[str, Any]:
    payload: dict[str, Any] = {"role": item.role, "content": item.content}
    if item.name:
        payload["name"] = item.name
    if item.tool_call_id:
        payload["tool_call_id"] = item.tool_call_id
    if item.tool_calls:
        payload["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": (
                        json.dumps(call.arguments)
                        if isinstance(call.arguments, dict)
                        else str(call.arguments)
                    ),
                },
            }
            for call in item.tool_calls
        ]
    return payload


def _serialize_openai_tools(tools: list[ToolDefinition] | None) -> list[dict[str, Any]] | None:
    if not tools:
        return None
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
            },
        }
        for tool in tools
    ]


def _extract_error_message(payload: object) -> str | None:
    if isinstance(payload, str):
        collapsed = " ".join(payload.split())
        return collapsed or None
    if not isinstance(payload, dict):
        return None

    for key in ("message", "detail", "error_description"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())

    nested_error = payload.get("error")
    if nested_error is not None:
        return _extract_error_message(nested_error)

    return None


def _response_error_detail(response: httpx.Response) -> str | None:
    try:
        detail = _extract_error_message(response.json())
    except ValueError:
        detail = None

    if detail:
        return detail[:240]

    raw_text = " ".join(response.text.split())
    return raw_text[:240] if raw_text else None


def _classify_http_error(status_code: int) -> tuple[RouterErrorType, bool]:
    if status_code == 429:
        return (RouterErrorType.RATE_LIMIT, True)
    if status_code in {401, 402, 403}:
        return (RouterErrorType.AUTH, False)
    if status_code >= 500:
        return (RouterErrorType.UPSTREAM_5XX, True)
    return (RouterErrorType.BAD_REQUEST, False)


def _openrouter_headers(settings: Settings) -> dict[str, str]:
    return {
        "HTTP-Referer": settings.api_base_url,
        "X-Title": settings.app_name,
    }


class OpenAICompatibleAdapter:
    def __init__(
        self,
        *,
        provider_name: str,
        base_url: str,
        api_key: str = "",
        extra_headers: dict[str, str] | None = None,
        require_api_key: bool = True,
        include_stream_usage: bool = True,
    ) -> None:
        self._provider_name = provider_name
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._extra_headers = extra_headers or {}
        self._require_api_key = require_api_key
        self._include_stream_usage = include_stream_usage

    def _build_payload(
        self,
        request: ProviderRequest,
        *,
        stream: bool,
        include_stream_usage: bool | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": request.model,
            "messages": [_serialize_openai_message(item) for item in request.messages],
            "temperature": request.temperature,
            "stream": stream,
        }
        serialized_tools = _serialize_openai_tools(request.tools)
        if serialized_tools:
            payload["tools"] = serialized_tools
        if request.tool_choice is not None:
            payload["tool_choice"] = request.tool_choice
        if request.response_format is not None:
            payload["response_format"] = request.response_format
        use_stream_opts = self._include_stream_usage if include_stream_usage is None else include_stream_usage
        if stream and use_stream_opts:
            payload["stream_options"] = {"include_usage": True}
        return payload

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            **self._extra_headers,
        }
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    async def generate(self, request: ProviderRequest) -> ProviderResponse:
        if self._require_api_key and not self._api_key:
            raise RouterCallError(
                error_type=RouterErrorType.AUTH,
                message=f"{self._provider_name} API key is missing",
                retryable=False,
            )

        payload = self._build_payload(request, stream=False)
        timeout_seconds = max(request.timeout_ms, 1) / 1000
        headers = self._headers()

        try:
            async with managed_http_client(httpx.AsyncClient, timeout=timeout_seconds) as client:
                response = await client.post(
                    f"{self._base_url}/chat/completions",
                    json=payload,
                    headers=headers,
                )
        except httpx.TimeoutException as exc:
            raise RouterCallError(
                error_type=RouterErrorType.TIMEOUT,
                message=f"{self._provider_name} request timed out",
                retryable=True,
            ) from exc
        except httpx.RequestError as exc:
            raise RouterCallError(
                error_type=RouterErrorType.NETWORK,
                message=f"{self._provider_name} request failed",
                retryable=True,
            ) from exc

        if response.status_code >= 400:
            error_type, retryable = _classify_http_error(response.status_code)
            detail = _response_error_detail(response)
            message = f"{self._provider_name} returned HTTP {response.status_code}"
            if detail:
                message = f"{message}: {detail}"
            raise RouterCallError(
                error_type=error_type,
                message=message,
                retryable=retryable,
                status_code=response.status_code,
            )

        try:
            response_payload = _OpenAIResponse.model_validate(response.json())
        except (ValidationError, ValueError) as exc:
            raise RouterCallError(
                error_type=RouterErrorType.SCHEMA_ERROR,
                message=f"{self._provider_name} returned malformed payload",
                retryable=False,
            ) from exc

        if not response_payload.choices:
            raise RouterCallError(
                error_type=RouterErrorType.SCHEMA_ERROR,
                message=f"{self._provider_name} returned no choices",
                retryable=False,
            )

        choice = response_payload.choices[0]
        try:
            content = _normalize_message_content(choice.message.content)
        except TypeError as exc:
            raise RouterCallError(
                error_type=RouterErrorType.SCHEMA_ERROR,
                message=f"{self._provider_name} returned malformed payload",
                retryable=False,
            ) from exc

        raw_dump = response_payload.model_dump(mode="json")
        return ProviderResponse(
            provider=request.provider,
            model=request.model,
            content=content,
            raw_payload=raw_dump,
            usage=extract_usage_from_payload(raw_dump),
            tool_calls=_parse_openai_tool_calls(choice.message.tool_calls),
            finish_reason=choice.finish_reason,
        )

    async def stream_generate(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamChunk]:
        if self._require_api_key and not self._api_key:
            raise RouterCallError(
                error_type=RouterErrorType.AUTH,
                message=f"{self._provider_name} API key is missing",
                retryable=False,
            )

        timeout_seconds = max(request.timeout_ms, 1) / 1000
        headers = self._headers()

        text_parts: list[str] = []
        usage_payload: dict[str, Any] = {}
        finish_reason: str | None = None
        tool_call_accumulators: dict[int, dict[str, str]] = {}

        # Some local OpenAI-compatible servers (older vLLM / LM Studio) reject `stream_options`.
        stream_usage_attempts = [True, False] if self._include_stream_usage else [False]

        try:
            async with managed_http_client(httpx.AsyncClient, timeout=timeout_seconds) as client:
                for attempt_idx, use_stream_usage in enumerate(stream_usage_attempts):
                    payload = self._build_payload(
                        request,
                        stream=True,
                        include_stream_usage=use_stream_usage,
                    )
                    async with client.stream(
                        "POST",
                        f"{self._base_url}/chat/completions",
                        json=payload,
                        headers=headers,
                    ) as response:
                        if response.status_code >= 400:
                            await response.aread()
                            detail = _response_error_detail(response)
                            if (
                                response.status_code == 400
                                and use_stream_usage
                                and attempt_idx + 1 < len(stream_usage_attempts)
                                and detail
                                and "stream_options" in detail.lower()
                            ):
                                continue
                            error_type, retryable = _classify_http_error(response.status_code)
                            message = f"{self._provider_name} returned HTTP {response.status_code}"
                            if detail:
                                message = f"{message}: {detail}"
                            raise RouterCallError(
                                error_type=error_type,
                                message=message,
                                retryable=retryable,
                                status_code=response.status_code,
                            )

                        async for raw_line in response.aiter_lines():
                            line = raw_line.strip()
                            if not line or not line.startswith("data:"):
                                continue
                            data_str = line[5:].strip()
                            if data_str == "[DONE]":
                                break
                            try:
                                chunk_json = json.loads(data_str)
                            except ValueError:
                                continue
                            if not isinstance(chunk_json, dict):
                                continue
                            if isinstance(chunk_json.get("usage"), dict):
                                usage_payload = chunk_json["usage"]
                            choices = chunk_json.get("choices")
                            if not isinstance(choices, list) or not choices:
                                continue
                            choice = choices[0]
                            if not isinstance(choice, dict):
                                continue
                            if choice.get("finish_reason"):
                                finish_reason = str(choice["finish_reason"])
                            delta = choice.get("delta")
                            if not isinstance(delta, dict):
                                continue
                            raw_content = delta.get("content")
                            if raw_content:
                                delta_text = _normalize_message_content(raw_content)
                                if delta_text:
                                    text_parts.append(delta_text)
                                    yield ProviderStreamChunk(delta_text=delta_text)
                            raw_tool_deltas = delta.get("tool_calls")
                            if isinstance(raw_tool_deltas, list):
                                for item in raw_tool_deltas:
                                    if not isinstance(item, dict):
                                        continue
                                    idx = int(item.get("index", 0) or 0)
                                    acc = tool_call_accumulators.setdefault(
                                        idx, {"id": f"call_{idx}", "name": "", "arguments": ""}
                                    )
                                    if item.get("id"):
                                        acc["id"] = str(item["id"])
                                    fn = item.get("function")
                                    if isinstance(fn, dict):
                                        if fn.get("name"):
                                            acc["name"] += str(fn["name"])
                                        if fn.get("arguments"):
                                            acc["arguments"] += str(fn["arguments"])
                        break
        except RouterCallError:
            raise
        except httpx.TimeoutException as exc:
            raise RouterCallError(
                error_type=RouterErrorType.TIMEOUT,
                message=f"{self._provider_name} stream timed out",
                retryable=True,
            ) from exc
        except httpx.RequestError as exc:
            raise RouterCallError(
                error_type=RouterErrorType.NETWORK,
                message=f"{self._provider_name} stream failed",
                retryable=True,
            ) from exc

        tool_calls = [
            ToolCall(
                id=acc["id"],
                name=acc["name"],
                arguments=_parse_tool_arguments(acc["arguments"]),
            )
            for _, acc in sorted(tool_call_accumulators.items())
            if acc["name"]
        ]
        full_text = "".join(text_parts)
        raw_payload = {"streamed": True, "usage": usage_payload, "finish_reason": finish_reason}
        yield ProviderStreamChunk(
            response=ProviderResponse(
                provider=request.provider,
                model=request.model,
                content=full_text,
                raw_payload=raw_payload,
                usage=extract_usage_from_payload(raw_payload),
                tool_calls=tool_calls,
                finish_reason=finish_reason,
            )
        )


class OllamaAdapter:
    def __init__(self, *, base_url: str) -> None:
        self._base_url = base_url.rstrip("/")

    def _build_payload(self, request: ProviderRequest, *, stream: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": request.model,
            "messages": [_serialize_openai_message(item) for item in request.messages],
            "stream": stream,
            "options": {"temperature": request.temperature},
        }
        if request.response_format is not None:
            fmt_type = str(request.response_format.get("type") or "").strip().lower()
            if fmt_type == "json_schema" and isinstance(request.response_format.get("json_schema"), dict):
                schema = request.response_format["json_schema"].get("schema")
                payload["format"] = schema if isinstance(schema, dict) else "json"
            elif fmt_type in {"json_object", "json"}:
                payload["format"] = "json"
        serialized_tools = _serialize_openai_tools(request.tools)
        if serialized_tools:
            payload["tools"] = serialized_tools
        return payload

    async def generate(self, request: ProviderRequest) -> ProviderResponse:
        payload = self._build_payload(request, stream=False)
        timeout_seconds = max(request.timeout_ms, 1) / 1000

        try:
            async with managed_http_client(httpx.AsyncClient, timeout=timeout_seconds) as client:
                response = await client.post(f"{self._base_url}/api/chat", json=payload)
        except httpx.TimeoutException as exc:
            raise RouterCallError(
                error_type=RouterErrorType.TIMEOUT,
                message="ollama request timed out",
                retryable=True,
            ) from exc
        except httpx.RequestError as exc:
            raise RouterCallError(
                error_type=RouterErrorType.NETWORK,
                message="ollama request failed",
                retryable=True,
            ) from exc

        if response.status_code >= 400:
            error_type, retryable = _classify_http_error(response.status_code)
            raise RouterCallError(
                error_type=error_type,
                message=f"ollama returned HTTP {response.status_code}",
                retryable=retryable,
                status_code=response.status_code,
            )

        try:
            response_payload = _OllamaResponse.model_validate(response.json())
        except (ValidationError, ValueError) as exc:
            raise RouterCallError(
                error_type=RouterErrorType.SCHEMA_ERROR,
                message="ollama returned malformed payload",
                retryable=False,
            ) from exc

        return ProviderResponse(
            provider=request.provider,
            model=request.model,
            content=response_payload.message.content,
            raw_payload=response_payload.model_dump(mode="json"),
            usage={
                "prompt_tokens": response_payload.prompt_eval_count or 0,
                "completion_tokens": response_payload.eval_count or 0,
                "total_tokens": (response_payload.prompt_eval_count or 0) + (response_payload.eval_count or 0),
            },
            tool_calls=_parse_openai_tool_calls(response_payload.message.tool_calls),
            finish_reason=response_payload.done_reason,
        )

    async def stream_generate(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamChunk]:
        payload = self._build_payload(request, stream=True)
        timeout_seconds = max(request.timeout_ms, 1) / 1000
        text_parts: list[str] = []
        prompt_tokens = 0
        completion_tokens = 0
        finish_reason: str | None = None
        collected_tool_calls: list[dict[str, Any]] = []

        try:
            async with managed_http_client(httpx.AsyncClient, timeout=timeout_seconds) as client:
                async with client.stream("POST", f"{self._base_url}/api/chat", json=payload) as response:
                    if response.status_code >= 400:
                        await response.aread()
                        error_type, retryable = _classify_http_error(response.status_code)
                        raise RouterCallError(
                            error_type=error_type,
                            message=f"ollama returned HTTP {response.status_code}",
                            retryable=retryable,
                            status_code=response.status_code,
                        )
                    async for raw_line in response.aiter_lines():
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            chunk = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(chunk, dict):
                            continue
                        msg = chunk.get("message")
                        if isinstance(msg, dict):
                            delta = msg.get("content")
                            if isinstance(delta, str) and delta:
                                text_parts.append(delta)
                                yield ProviderStreamChunk(delta_text=delta)
                            if isinstance(msg.get("tool_calls"), list):
                                collected_tool_calls.extend(msg["tool_calls"])
                        if chunk.get("done"):
                            prompt_tokens = int(chunk.get("prompt_eval_count") or 0)
                            completion_tokens = int(chunk.get("eval_count") or 0)
                            finish_reason = chunk.get("done_reason")
                            break
        except RouterCallError:
            raise
        except httpx.TimeoutException as exc:
            raise RouterCallError(
                error_type=RouterErrorType.TIMEOUT,
                message="ollama stream timed out",
                retryable=True,
            ) from exc
        except httpx.RequestError as exc:
            raise RouterCallError(
                error_type=RouterErrorType.NETWORK,
                message="ollama stream failed",
                retryable=True,
            ) from exc

        yield ProviderStreamChunk(
            response=ProviderResponse(
                provider=request.provider,
                model=request.model,
                content="".join(text_parts),
                raw_payload={"streamed": True, "done_reason": finish_reason},
                usage={
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
                tool_calls=_parse_openai_tool_calls(collected_tool_calls),
                finish_reason=finish_reason,
            )
        )


class AnthropicAdapter:
    """Native Anthropic Messages API adapter (non-streaming + SSE content_block_delta streaming)."""

    _ANTHROPIC_VERSION = "2023-06-01"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://api.anthropic.com",
        max_tokens: int = 4096,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._max_tokens = max_tokens

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self._api_key,
            "anthropic-version": self._ANTHROPIC_VERSION,
            "Content-Type": "application/json",
        }

    def _build_payload(self, request: ProviderRequest, *, stream: bool) -> dict[str, Any]:
        system_parts: list[str] = []
        messages: list[dict[str, Any]] = []
        for item in request.messages:
            if item.role == "system":
                if item.content.strip():
                    system_parts.append(item.content.strip())
                continue
            role = "user" if item.role in {"user", "tool"} else "assistant"
            text = item.content
            if item.role == "tool" and item.tool_call_id:
                content_block: Any = [
                    {
                        "type": "tool_result",
                        "tool_use_id": item.tool_call_id,
                        "content": text,
                    }
                ]
            elif item.tool_calls:
                blocks: list[dict[str, Any]] = []
                if text:
                    blocks.append({"type": "text", "text": text})
                for call in item.tool_calls:
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": call.id,
                            "name": call.name,
                            "input": call.arguments if isinstance(call.arguments, dict) else {},
                        }
                    )
                content_block = blocks
            else:
                content_block = text

            if messages and messages[-1]["role"] == role and isinstance(messages[-1]["content"], str) and isinstance(content_block, str):
                messages[-1]["content"] = f"{messages[-1]['content']}\n\n{content_block}"
            else:
                messages.append({"role": role, "content": content_block})

        if not messages:
            messages.append({"role": "user", "content": "Respond to the system instructions."})

        if request.response_format is not None:
            fmt_type = str(request.response_format.get("type") or "").strip().lower()
            if fmt_type in {"json_object", "json_schema", "json"}:
                system_parts.append("Return ONLY a valid JSON object with no surrounding markdown fences or prose.")

        payload: dict[str, Any] = {
            "model": request.model,
            "max_tokens": self._max_tokens,
            "temperature": request.temperature,
            "messages": messages,
            "stream": stream,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)
        if request.tools:
            payload["tools"] = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.parameters,
                }
                for tool in request.tools
            ]
        return payload

    def _endpoint(self) -> str:
        if self._base_url.endswith("/v1"):
            return f"{self._base_url}/messages"
        return f"{self._base_url}/v1/messages"

    async def generate(self, request: ProviderRequest) -> ProviderResponse:
        if not self._api_key:
            raise RouterCallError(
                error_type=RouterErrorType.AUTH,
                message="anthropic API key is missing",
                retryable=False,
            )

        payload = self._build_payload(request, stream=False)
        timeout_seconds = max(request.timeout_ms, 1) / 1000

        try:
            async with managed_http_client(httpx.AsyncClient, timeout=timeout_seconds) as client:
                response = await client.post(self._endpoint(), json=payload, headers=self._headers())
        except httpx.TimeoutException as exc:
            raise RouterCallError(
                error_type=RouterErrorType.TIMEOUT,
                message="anthropic request timed out",
                retryable=True,
            ) from exc
        except httpx.RequestError as exc:
            raise RouterCallError(
                error_type=RouterErrorType.NETWORK,
                message="anthropic request failed",
                retryable=True,
            ) from exc

        if response.status_code >= 400:
            error_type, retryable = _classify_http_error(response.status_code)
            detail = _response_error_detail(response)
            message = f"anthropic returned HTTP {response.status_code}"
            if detail:
                message = f"{message}: {detail}"
            raise RouterCallError(
                error_type=error_type,
                message=message,
                retryable=retryable,
                status_code=response.status_code,
            )

        try:
            body = response.json()
        except ValueError as exc:
            raise RouterCallError(
                error_type=RouterErrorType.SCHEMA_ERROR,
                message="anthropic returned malformed JSON payload",
                retryable=False,
            ) from exc

        if not isinstance(body, dict) or not isinstance(body.get("content"), list):
            raise RouterCallError(
                error_type=RouterErrorType.SCHEMA_ERROR,
                message="anthropic returned malformed payload",
                retryable=False,
            )

        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        for idx, block in enumerate(body["content"]):
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "text" and isinstance(block.get("text"), str):
                text_parts.append(block["text"])
            elif block_type == "tool_use" and block.get("name"):
                tool_calls.append(
                    ToolCall(
                        id=str(block.get("id") or f"toolu_{idx}"),
                        name=str(block["name"]),
                        arguments=_parse_tool_arguments(block.get("input")),
                    )
                )

        usage_raw_obj = body.get("usage")
        usage_raw: dict[str, Any] = usage_raw_obj if isinstance(usage_raw_obj, dict) else {}
        prompt_tokens = int(usage_raw.get("input_tokens") or 0)
        completion_tokens = int(usage_raw.get("output_tokens") or 0)
        return ProviderResponse(
            provider=request.provider,
            model=request.model,
            content="".join(text_parts),
            raw_payload=body,
            usage={
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
            tool_calls=tool_calls,
            finish_reason=str(body.get("stop_reason")) if body.get("stop_reason") else None,
        )

    async def stream_generate(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamChunk]:
        if not self._api_key:
            raise RouterCallError(
                error_type=RouterErrorType.AUTH,
                message="anthropic API key is missing",
                retryable=False,
            )

        payload = self._build_payload(request, stream=True)
        timeout_seconds = max(request.timeout_ms, 1) / 1000
        text_parts: list[str] = []
        prompt_tokens = 0
        completion_tokens = 0
        finish_reason: str | None = None
        tool_blocks: dict[int, dict[str, str]] = {}

        try:
            async with managed_http_client(httpx.AsyncClient, timeout=timeout_seconds) as client:
                async with client.stream(
                    "POST",
                    self._endpoint(),
                    json=payload,
                    headers=self._headers(),
                ) as response:
                    if response.status_code >= 400:
                        await response.aread()
                        error_type, retryable = _classify_http_error(response.status_code)
                        detail = _response_error_detail(response)
                        message = f"anthropic returned HTTP {response.status_code}"
                        if detail:
                            message = f"{message}: {detail}"
                        raise RouterCallError(
                            error_type=error_type,
                            message=message,
                            retryable=retryable,
                            status_code=response.status_code,
                        )

                    async for raw_line in response.aiter_lines():
                        line = raw_line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if not data_str or data_str == "[DONE]":
                            continue
                        try:
                            event = json.loads(data_str)
                        except ValueError:
                            continue
                        if not isinstance(event, dict):
                            continue
                        ev_type = event.get("type")
                        if ev_type == "message_start":
                            msg = event.get("message")
                            if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
                                prompt_tokens = int(msg["usage"].get("input_tokens") or 0)
                        elif ev_type == "content_block_start":
                            block = event.get("content_block")
                            idx = int(event.get("index", 0) or 0)
                            if isinstance(block, dict) and block.get("type") == "tool_use":
                                tool_blocks[idx] = {
                                    "id": str(block.get("id") or f"toolu_{idx}"),
                                    "name": str(block.get("name") or ""),
                                    "arguments": "",
                                }
                        elif ev_type == "content_block_delta":
                            delta = event.get("delta")
                            idx = int(event.get("index", 0) or 0)
                            if isinstance(delta, dict):
                                if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                                    chunk_text = delta["text"]
                                    if chunk_text:
                                        text_parts.append(chunk_text)
                                        yield ProviderStreamChunk(delta_text=chunk_text)
                                elif delta.get("type") == "input_json_delta" and idx in tool_blocks:
                                    partial = delta.get("partial_json")
                                    if isinstance(partial, str):
                                        tool_blocks[idx]["arguments"] += partial
                        elif ev_type == "message_delta":
                            delta = event.get("delta")
                            if isinstance(delta, dict) and delta.get("stop_reason"):
                                finish_reason = str(delta["stop_reason"])
                            usage = event.get("usage")
                            if isinstance(usage, dict) and usage.get("output_tokens") is not None:
                                completion_tokens = int(usage["output_tokens"] or 0)
                        elif ev_type == "error":
                            err_obj = event.get("error")
                            err_code = str(err_obj.get("type") or "") if isinstance(err_obj, dict) else ""
                            err_msg = (
                                str(err_obj.get("message") or err_code or "anthropic stream error")
                                if isinstance(err_obj, dict)
                                else "anthropic stream error"
                            )
                            retryable = err_code in {"overloaded_error", "rate_limit_error", "api_error"}
                            if err_code == "rate_limit_error":
                                error_type = RouterErrorType.RATE_LIMIT
                            elif err_code in {"authentication_error", "permission_error"}:
                                error_type = RouterErrorType.AUTH
                            elif err_code == "invalid_request_error":
                                error_type = RouterErrorType.BAD_REQUEST
                            elif retryable:
                                error_type = RouterErrorType.UPSTREAM_5XX
                            else:
                                error_type = RouterErrorType.UNKNOWN
                            raise RouterCallError(
                                error_type=error_type,
                                message=err_msg,
                                retryable=retryable,
                            )
        except RouterCallError:
            raise
        except httpx.TimeoutException as exc:
            raise RouterCallError(
                error_type=RouterErrorType.TIMEOUT,
                message="anthropic stream timed out",
                retryable=True,
            ) from exc
        except httpx.RequestError as exc:
            raise RouterCallError(
                error_type=RouterErrorType.NETWORK,
                message="anthropic stream failed",
                retryable=True,
            ) from exc

        tool_calls = [
            ToolCall(
                id=acc["id"],
                name=acc["name"],
                arguments=_parse_tool_arguments(acc["arguments"]),
            )
            for _, acc in sorted(tool_blocks.items())
            if acc["name"]
        ]
        yield ProviderStreamChunk(
            response=ProviderResponse(
                provider=request.provider,
                model=request.model,
                content="".join(text_parts),
                raw_payload={"streamed": True, "stop_reason": finish_reason},
                usage={
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
                tool_calls=tool_calls,
                finish_reason=finish_reason,
            )
        )


class GeminiAdapter:
    """Native Google Gemini GenerateContent API adapter (non-streaming + SSE alt=sse streaming)."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")

    def _headers(self) -> dict[str, str]:
        return {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }

    def _build_payload(self, request: ProviderRequest) -> dict[str, Any]:
        system_parts: list[str] = []
        contents: list[dict[str, Any]] = []
        for item in request.messages:
            if item.role == "system":
                if item.content.strip():
                    system_parts.append(item.content.strip())
                continue
            role = "model" if item.role == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": item.content}]})

        if not contents:
            contents.append({"role": "user", "parts": [{"text": "Respond to the system instructions."}]})

        gen_config: dict[str, Any] = {"temperature": request.temperature}
        if request.response_format is not None:
            fmt_type = str(request.response_format.get("type") or "").strip().lower()
            if fmt_type in {"json_object", "json_schema", "json"}:
                gen_config["responseMimeType"] = "application/json"

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": gen_config,
        }
        if system_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
        if request.tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": tool.name,
                            "description": tool.description,
                            "parameters": tool.parameters,
                        }
                        for tool in request.tools
                    ]
                }
            ]
        return payload

    def _endpoint(self, model: str, *, stream: bool) -> str:
        clean_model = model.removeprefix("models/")
        if stream:
            return f"{self._base_url}/models/{clean_model}:streamGenerateContent?alt=sse"
        return f"{self._base_url}/models/{clean_model}:generateContent"

    @staticmethod
    def _extract_parts(body: dict[str, Any]) -> tuple[str, list[ToolCall], str | None]:
        candidates = body.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            return "", [], None
        first = candidates[0]
        if not isinstance(first, dict):
            return "", [], None
        finish_reason = str(first.get("finishReason")) if first.get("finishReason") else None
        content = first.get("content")
        if not isinstance(content, dict) or not isinstance(content.get("parts"), list):
            return "", [], finish_reason
        texts: list[str] = []
        tool_calls: list[ToolCall] = []
        for idx, part in enumerate(content["parts"]):
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("text"), str):
                texts.append(part["text"])
            fc = part.get("functionCall")
            if isinstance(fc, dict) and fc.get("name"):
                tool_calls.append(
                    ToolCall(
                        id=f"gemini_call_{idx}",
                        name=str(fc["name"]),
                        arguments=_parse_tool_arguments(fc.get("args")),
                    )
                )
        return "".join(texts), tool_calls, finish_reason

    @staticmethod
    def _extract_usage(body: dict[str, Any]) -> dict[str, int | float]:
        meta = body.get("usageMetadata")
        if not isinstance(meta, dict):
            return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        prompt_tokens = int(meta.get("promptTokenCount") or 0)
        completion_tokens = int(meta.get("candidatesTokenCount") or 0)
        total_tokens = int(meta.get("totalTokenCount") or (prompt_tokens + completion_tokens))
        return {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        }

    async def generate(self, request: ProviderRequest) -> ProviderResponse:
        if not self._api_key:
            raise RouterCallError(
                error_type=RouterErrorType.AUTH,
                message="gemini API key is missing",
                retryable=False,
            )

        payload = self._build_payload(request)
        timeout_seconds = max(request.timeout_ms, 1) / 1000

        try:
            async with managed_http_client(httpx.AsyncClient, timeout=timeout_seconds) as client:
                response = await client.post(
                    self._endpoint(request.model, stream=False),
                    json=payload,
                    headers=self._headers(),
                )
        except httpx.TimeoutException as exc:
            raise RouterCallError(
                error_type=RouterErrorType.TIMEOUT,
                message="gemini request timed out",
                retryable=True,
            ) from exc
        except httpx.RequestError as exc:
            raise RouterCallError(
                error_type=RouterErrorType.NETWORK,
                message="gemini request failed",
                retryable=True,
            ) from exc

        if response.status_code >= 400:
            error_type, retryable = _classify_http_error(response.status_code)
            detail = _response_error_detail(response)
            message = f"gemini returned HTTP {response.status_code}"
            if detail:
                message = f"{message}: {detail}"
            raise RouterCallError(
                error_type=error_type,
                message=message,
                retryable=retryable,
                status_code=response.status_code,
            )

        try:
            body = response.json()
        except ValueError as exc:
            raise RouterCallError(
                error_type=RouterErrorType.SCHEMA_ERROR,
                message="gemini returned malformed JSON payload",
                retryable=False,
            ) from exc

        if not isinstance(body, dict) or not isinstance(body.get("candidates"), list) or not body["candidates"]:
            raise RouterCallError(
                error_type=RouterErrorType.SCHEMA_ERROR,
                message="gemini returned no candidates",
                retryable=False,
            )

        text, tool_calls, finish_reason = self._extract_parts(body)
        return ProviderResponse(
            provider=request.provider,
            model=request.model,
            content=text,
            raw_payload=body,
            usage=self._extract_usage(body),
            tool_calls=tool_calls,
            finish_reason=finish_reason,
        )

    async def stream_generate(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamChunk]:
        if not self._api_key:
            raise RouterCallError(
                error_type=RouterErrorType.AUTH,
                message="gemini API key is missing",
                retryable=False,
            )

        payload = self._build_payload(request)
        timeout_seconds = max(request.timeout_ms, 1) / 1000
        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        usage: dict[str, int | float] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        finish_reason: str | None = None

        try:
            async with managed_http_client(httpx.AsyncClient, timeout=timeout_seconds) as client:
                async with client.stream(
                    "POST",
                    self._endpoint(request.model, stream=True),
                    json=payload,
                    headers=self._headers(),
                ) as response:
                    if response.status_code >= 400:
                        await response.aread()
                        error_type, retryable = _classify_http_error(response.status_code)
                        detail = _response_error_detail(response)
                        message = f"gemini returned HTTP {response.status_code}"
                        if detail:
                            message = f"{message}: {detail}"
                        raise RouterCallError(
                            error_type=error_type,
                            message=message,
                            retryable=retryable,
                            status_code=response.status_code,
                        )

                    async for raw_line in response.aiter_lines():
                        line = raw_line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if not data_str or data_str == "[DONE]":
                            continue
                        try:
                            frame = json.loads(data_str)
                        except ValueError:
                            continue
                        if not isinstance(frame, dict):
                            continue
                        if isinstance(frame.get("usageMetadata"), dict):
                            usage = self._extract_usage(frame)
                        delta_text, frame_tools, frame_finish = self._extract_parts(frame)
                        if delta_text:
                            text_parts.append(delta_text)
                            yield ProviderStreamChunk(delta_text=delta_text)
                        if frame_tools:
                            tool_calls.extend(frame_tools)
                        if frame_finish:
                            finish_reason = frame_finish
        except RouterCallError:
            raise
        except httpx.TimeoutException as exc:
            raise RouterCallError(
                error_type=RouterErrorType.TIMEOUT,
                message="gemini stream timed out",
                retryable=True,
            ) from exc
        except httpx.RequestError as exc:
            raise RouterCallError(
                error_type=RouterErrorType.NETWORK,
                message="gemini stream failed",
                retryable=True,
            ) from exc

        yield ProviderStreamChunk(
            response=ProviderResponse(
                provider=request.provider,
                model=request.model,
                content="".join(text_parts),
                raw_payload={"streamed": True, "finish_reason": finish_reason},
                usage=usage,
                tool_calls=tool_calls,
                finish_reason=finish_reason,
            )
        )


def _build_default_adapters(settings: Settings) -> dict[str, ProviderAdapter]:
    return {
        "openai": OpenAICompatibleAdapter(
            provider_name="openai",
            api_key=settings.openai_api_key,
            base_url=settings.openai_base_url,
        ),
        "openrouter": OpenAICompatibleAdapter(
            provider_name="openrouter",
            api_key=settings.openrouter_api_key,
            base_url=settings.openrouter_base_url,
            extra_headers=_openrouter_headers(settings),
        ),
        "anthropic": AnthropicAdapter(
            api_key=settings.anthropic_api_key,
            base_url=settings.anthropic_base_url,
        ),
        "gemini": GeminiAdapter(
            api_key=settings.gemini_api_key,
            base_url=settings.gemini_base_url,
        ),
        "openai_compatible": OpenAICompatibleAdapter(
            provider_name="openai_compatible",
            api_key=settings.openai_compatible_api_key,
            base_url=settings.openai_compatible_base_url,
            require_api_key=False,
            include_stream_usage=True,
        ),
        "cerebras": OpenAICompatibleAdapter(
            provider_name="cerebras",
            api_key=settings.cerebras_api_key,
            base_url=settings.cerebras_base_url,
        ),
        "ollama": OllamaAdapter(base_url=settings.ollama_base_url),
    }


class LLMRouter:
    def __init__(
        self,
        *,
        settings: Settings | None = None,
        pipeline_config: SelfRagConfig | None = None,
        adapters: dict[str, ProviderAdapter] | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._pipeline_config = (
            pipeline_config
            or (load_pipeline_config(self._settings) if settings is not None else get_pipeline_config())
        )
        self._adapters = adapters or _build_default_adapters(self._settings)

    def _resolve_node_config(self, node_name: str) -> LLMNodeConfig:
        nodes = self._pipeline_config.llm.nodes
        if node_name in nodes:
            return nodes[node_name]
        if "answer_generator" in nodes:
            return nodes["answer_generator"]
        primary_provider = self._pipeline_config.llm.fallback_chain[0]
        model = self._pipeline_config.llm.fallback_models.get(primary_provider, "openai/gpt-5.4-mini")
        return LLMNodeConfig(provider=primary_provider, model=model)

    def _build_success_result(
        self,
        *,
        node_name: str,
        node_config: LLMNodeConfig,
        provider_name: str,
        model_name: str,
        previous_provider: str,
        provider_index: int,
        attempt: int,
        started: float,
        response: ProviderResponse,
        trace: list[ProviderTraceEntry],
    ) -> RouterCallResult:
        cost_calculator = get_cost_calculator(self._settings)
        duration_ms = round((time.perf_counter() - started) * 1000, 3)
        usage = response.usage or {}
        tokens_in = int(usage.get("prompt_tokens", 0) or 0)
        tokens_out = int(usage.get("completion_tokens", 0) or 0)
        provider_reported_cost = float(usage.get("cost", 0.0) or 0.0)
        estimated_cost = cost_calculator.estimate_cost(
            provider=provider_name,
            model=model_name,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
        )
        trace.append(
            ProviderTraceEntry(
                node_name=node_name,
                provider=provider_name,
                model=model_name,
                attempt=attempt,
                success=True,
                duration_ms=duration_ms,
                fallback_from=previous_provider if provider_name != node_config.provider else None,
                fallback_attempt=provider_index,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                estimated_cost_usd=estimated_cost,
                provider_reported_cost_usd=provider_reported_cost,
            )
        )
        metrics.inc(
            "selfrag_provider_calls_total",
            provider=provider_name,
            model=model_name,
            node=node_name,
            success=True,
        )
        metrics.observe(
            "selfrag_provider_call_latency_ms",
            duration_ms,
            provider=provider_name,
            model=model_name,
            node=node_name,
        )
        metrics.inc("selfrag_provider_tokens_in_total", tokens_in, provider=provider_name, model=model_name)
        metrics.inc("selfrag_provider_tokens_out_total", tokens_out, provider=provider_name, model=model_name)
        metrics.observe(
            "selfrag_provider_estimated_cost_usd",
            estimated_cost,
            provider=provider_name,
            model=model_name,
        )
        logger.info(
            LogEvent.PROVIDER_CALL_COMPLETED,
            extra={
                "provider": provider_name,
                "model": model_name,
                "node_name": node_name,
                "attempt": attempt,
                "fallback_attempt": provider_index,
                "duration_ms": duration_ms,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "estimated_cost_usd": estimated_cost,
            },
        )
        return RouterCallResult(
            provider=provider_name,
            model=model_name,
            content=response.content,
            raw_payload=response.raw_payload,
            trace=trace,
            tool_calls=list(response.tool_calls),
            finish_reason=response.finish_reason,
        )

    def _record_failure(
        self,
        *,
        node_name: str,
        node_config: LLMNodeConfig,
        provider_name: str,
        model_name: str,
        previous_provider: str,
        provider_index: int,
        attempt: int,
        started: float,
        exc: RouterCallError,
        trace: list[ProviderTraceEntry],
    ) -> None:
        duration_ms = round((time.perf_counter() - started) * 1000, 3)
        trace.append(
            ProviderTraceEntry(
                node_name=node_name,
                provider=provider_name,
                model=model_name,
                attempt=attempt,
                success=False,
                duration_ms=duration_ms,
                error_type=exc.error_type,
                error_message=exc.message,
                fallback_from=previous_provider if provider_name != node_config.provider else None,
                fallback_attempt=provider_index,
            )
        )
        metrics.inc(
            "selfrag_provider_calls_total",
            provider=provider_name,
            model=model_name,
            node=node_name,
            success=False,
        )
        metrics.observe(
            "selfrag_provider_call_latency_ms",
            duration_ms,
            provider=provider_name,
            model=model_name,
            node=node_name,
        )
        metrics.inc(
            "selfrag_provider_errors_total",
            provider=provider_name,
            model=model_name,
            error_type=exc.error_type.value,
            node=node_name,
        )
        logger.warning(
            LogEvent.PROVIDER_CALL_FAILED,
            extra={
                "provider": provider_name,
                "model": model_name,
                "node_name": node_name,
                "attempt": attempt,
                "fallback_attempt": provider_index,
                "error_type": exc.error_type.value,
                "duration_ms": duration_ms,
            },
        )

    async def call_node(
        self,
        *,
        node_name: str,
        messages: list[ProviderMessage],
        temperature: float = 0.0,
        timeout_ms: int | None = None,
        tools: list[ToolDefinition] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> RouterCallResult:
        node_config = self._resolve_node_config(node_name)
        default_timeout = self._pipeline_config.llm.timeouts_ms.default
        generation_timeout = self._pipeline_config.llm.timeouts_ms.generation
        selected_timeout = timeout_ms or (generation_timeout if node_name == "answer_generator" else default_timeout)

        fallback_chain = [node_config.provider] + [
            provider for provider in self._pipeline_config.llm.fallback_chain if provider != node_config.provider
        ]

        attempts_per_provider = max(self._pipeline_config.llm.retries.transient_max + 1, 1)
        trace: list[ProviderTraceEntry] = []
        previous_provider = node_config.provider

        for provider_index, provider_name in enumerate(fallback_chain, start=1):
            if provider_name not in self._adapters:
                raise RouterCallError(
                    error_type=RouterErrorType.BAD_REQUEST,
                    message=f"Provider adapter '{provider_name}' is not configured",
                    retryable=False,
                    trace=trace,
                )

            model_name = (
                node_config.model
                if provider_name == node_config.provider
                else self._pipeline_config.llm.fallback_models.get(provider_name, node_config.model)
            )

            if provider_name != node_config.provider:
                logger.warning(
                    LogEvent.PROVIDER_FALLBACK,
                    extra={
                        "provider": provider_name,
                        "model": model_name,
                        "fallback_attempt": provider_index,
                        "fallback_from": previous_provider,
                        "node_name": node_name,
                    },
                )
                metrics.inc(
                    "selfrag_provider_fallback_total",
                    provider=provider_name,
                    model=model_name,
                    node=node_name,
                )

            for attempt in range(1, attempts_per_provider + 1):
                request = ProviderRequest(
                    provider=provider_name,
                    model=model_name,
                    node_name=node_name,
                    messages=[item.model_copy(deep=True) for item in messages],
                    timeout_ms=selected_timeout,
                    temperature=temperature,
                    tools=tools,
                    tool_choice=tool_choice,
                    response_format=response_format,
                    stream=False,
                )

                started = time.perf_counter()
                update_request_context(provider=provider_name, model=model_name, fallback_attempt=provider_index)
                logger.info(
                    LogEvent.PROVIDER_CALL_STARTED,
                    extra={
                        "provider": provider_name,
                        "model": model_name,
                        "fallback_attempt": provider_index,
                        "node_name": node_name,
                        "attempt": attempt,
                    },
                )

                with bind_request_context(provider=provider_name, model=model_name, fallback_attempt=provider_index):
                    with start_span(
                        "provider.call",
                        attributes={
                            "provider": provider_name,
                            "model": model_name,
                            "node": node_name,
                            "fallback": provider_name != node_config.provider,
                            "fallback_attempt": provider_index,
                            "retry_attempt": attempt,
                        },
                    ) as span:
                        try:
                            response = await self._adapters[provider_name].generate(request)
                            usage = response.usage or {}
                            span.set_attribute("tokens_in", int(usage.get("prompt_tokens", 0) or 0))
                            span.set_attribute("tokens_out", int(usage.get("completion_tokens", 0) or 0))
                        except RouterCallError as exc:
                            duration_ms = round((time.perf_counter() - started) * 1000, 3)
                            span.set_attribute("duration_ms", duration_ms)
                            span.set_attribute("error_type", exc.error_type.value)
                            self._record_failure(
                                node_name=node_name,
                                node_config=node_config,
                                provider_name=provider_name,
                                model_name=model_name,
                                previous_provider=previous_provider,
                                provider_index=provider_index,
                                attempt=attempt,
                                started=started,
                                exc=exc,
                                trace=trace,
                            )
                            if exc.retryable and attempt < attempts_per_provider:
                                previous_provider = provider_name
                                await asyncio.sleep(min(0.25 * (2 ** (attempt - 1)) + random.uniform(0.0, 0.1), 2.0))
                                continue
                            if exc.retryable or (
                                exc.status_code in {401, 402, 403} and provider_index < len(fallback_chain)
                            ):
                                previous_provider = provider_name
                                break

                            raise RouterCallError(
                                error_type=exc.error_type,
                                message=exc.message,
                                retryable=False,
                                status_code=exc.status_code,
                                trace=trace,
                            ) from exc

                return self._build_success_result(
                    node_name=node_name,
                    node_config=node_config,
                    provider_name=provider_name,
                    model_name=model_name,
                    previous_provider=previous_provider,
                    provider_index=provider_index,
                    attempt=attempt,
                    started=started,
                    response=response,
                    trace=trace,
                )
            previous_provider = provider_name

        raise RouterCallError(
            error_type=RouterErrorType.UNKNOWN,
            message=f"All providers failed for node '{node_name}'",
            retryable=True,
            trace=trace,
        )

    async def stream_node(
        self,
        *,
        node_name: str,
        messages: list[ProviderMessage],
        temperature: float = 0.0,
        timeout_ms: int | None = None,
        tools: list[ToolDefinition] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> AsyncIterator[RouterStreamEvent]:
        """Stream token deltas live from the provider, falling back if failure happens before first token."""
        node_config = self._resolve_node_config(node_name)
        default_timeout = self._pipeline_config.llm.timeouts_ms.default
        generation_timeout = self._pipeline_config.llm.timeouts_ms.generation
        selected_timeout = timeout_ms or (generation_timeout if node_name == "answer_generator" else default_timeout)

        fallback_chain = [node_config.provider] + [
            provider for provider in self._pipeline_config.llm.fallback_chain if provider != node_config.provider
        ]

        attempts_per_provider = max(self._pipeline_config.llm.retries.transient_max + 1, 1)
        trace: list[ProviderTraceEntry] = []
        previous_provider = node_config.provider

        for provider_index, provider_name in enumerate(fallback_chain, start=1):
            adapter = self._adapters.get(provider_name)
            if adapter is None:
                raise RouterCallError(
                    error_type=RouterErrorType.BAD_REQUEST,
                    message=f"Provider adapter '{provider_name}' is not configured",
                    retryable=False,
                    trace=trace,
                )

            model_name = (
                node_config.model
                if provider_name == node_config.provider
                else self._pipeline_config.llm.fallback_models.get(provider_name, node_config.model)
            )
            if provider_name != node_config.provider:
                logger.warning(
                    LogEvent.PROVIDER_FALLBACK,
                    extra={
                        "provider": provider_name,
                        "model": model_name,
                        "fallback_from": previous_provider,
                        "fallback_attempt": provider_index,
                        "node_name": node_name,
                    },
                )
                metrics.inc(
                    "selfrag_provider_fallback_total",
                    provider=provider_name,
                    model=model_name,
                    node=node_name,
                )
            stream_fn = getattr(adapter, "stream_generate", None)

            for attempt in range(1, attempts_per_provider + 1):
                request = ProviderRequest(
                    provider=provider_name,
                    model=model_name,
                    node_name=node_name,
                    messages=[item.model_copy(deep=True) for item in messages],
                    timeout_ms=selected_timeout,
                    temperature=temperature,
                    tools=tools,
                    tool_choice=tool_choice,
                    response_format=response_format,
                    stream=True,
                )
                started = time.perf_counter()
                emitted_any = False
                final_response: ProviderResponse | None = None
                try:
                    with bind_request_context(
                        provider=provider_name,
                        model=model_name,
                        fallback_attempt=provider_index,
                    ):
                        with start_span(
                            "llm.provider.stream",
                            attributes={
                                "node_name": node_name,
                                "provider": provider_name,
                                "model": model_name,
                                "attempt": attempt,
                                "fallback_attempt": provider_index,
                            },
                        ) as span:
                            if callable(stream_fn):
                                async for chunk in stream_fn(request):
                                    if chunk.delta_text:
                                        emitted_any = True
                                        yield RouterStreamEvent(kind="token", text=chunk.delta_text)
                                    if chunk.response is not None:
                                        final_response = chunk.response
                            else:
                                final_response = await adapter.generate(request)
                                if final_response.content:
                                    emitted_any = True
                                    yield RouterStreamEvent(kind="token", text=final_response.content)
                            span.set_attribute("duration_ms", round((time.perf_counter() - started) * 1000, 3))
                except RouterCallError as exc:
                    self._record_failure(
                        node_name=node_name,
                        node_config=node_config,
                        provider_name=provider_name,
                        model_name=model_name,
                        previous_provider=previous_provider,
                        provider_index=provider_index,
                        attempt=attempt,
                        started=started,
                        exc=exc,
                        trace=trace,
                    )
                    if not emitted_any and exc.retryable and attempt < attempts_per_provider:
                        previous_provider = provider_name
                        await asyncio.sleep(min(0.25 * (2 ** (attempt - 1)) + random.uniform(0.0, 0.1), 2.0))
                        continue
                    if not emitted_any and (
                        exc.retryable
                        or (exc.status_code in {401, 402, 403} and provider_index < len(fallback_chain))
                    ):
                        previous_provider = provider_name
                        break
                    raise RouterCallError(
                        error_type=exc.error_type,
                        message=exc.message,
                        retryable=exc.retryable and not emitted_any,
                        status_code=exc.status_code,
                        trace=trace,
                    ) from exc

                if final_response is None:
                    final_response = ProviderResponse(provider=provider_name, model=model_name, content="")

                result = self._build_success_result(
                    node_name=node_name,
                    node_config=node_config,
                    provider_name=provider_name,
                    model_name=model_name,
                    previous_provider=previous_provider,
                    provider_index=provider_index,
                    attempt=attempt,
                    started=started,
                    response=final_response,
                    trace=trace,
                )
                yield RouterStreamEvent(kind="final", result=result)
                return

            previous_provider = provider_name

        raise RouterCallError(
            error_type=RouterErrorType.UNKNOWN,
            message=f"All providers failed for node '{node_name}'",
            retryable=True,
            trace=trace,
        )
