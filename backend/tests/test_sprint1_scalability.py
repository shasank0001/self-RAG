from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from starlette.middleware.base import BaseHTTPMiddleware

from app.api.middleware.request_context import RequestContextMiddleware, get_request_context
from app.pipeline.graph import (
    _build_compiled_graph,
    build_graph_runtime,
    clear_graph_runtime_cache,
    get_graph_runtime,
)
from app.pipeline.state import GraphState
from app.services.ingestion.vector_index import InMemoryVectorIndex


def test_graph_runtime_is_cached_singleton_and_respects_overrides() -> None:
    clear_graph_runtime_cache()
    rt1 = build_graph_runtime()
    rt2 = build_graph_runtime()
    rt3 = get_graph_runtime()

    assert rt1 is rt2
    assert rt2 is rt3
    assert _build_compiled_graph(rt1, enable_token_streaming=True) is _build_compiled_graph(
        rt2, enable_token_streaming=True
    )

    custom_rt = build_graph_runtime(vector_index=InMemoryVectorIndex())
    assert custom_rt is not rt1

    clear_graph_runtime_cache()
    rt4 = build_graph_runtime()
    assert rt4 is not rt1


@pytest.mark.asyncio
async def test_sse_stream_releases_db_session_during_llm_generation_and_compacts_jsonb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.v1.routes import chat as chat_routes

    session_id = uuid4()
    user_id = uuid4()
    active_sessions = 0
    sessions_open_during_tokens: list[int] = []
    persisted_stream_events: list[dict[str, Any]] = []

    class _TrackingSession:
        async def __aenter__(self) -> _TrackingSession:
            nonlocal active_sessions
            active_sessions += 1
            return self

        async def __aexit__(self, *_args: Any) -> bool:
            nonlocal active_sessions
            active_sessions -= 1
            return False

        def add(self, _obj: Any) -> None:
            return None

        async def commit(self) -> None:
            return None

        async def execute(self, _stmt: Any) -> Any:
            return SimpleNamespace(scalar_one_or_none=lambda: None)

    async def fake_require_owner(_session: Any, *, session_id: Any, owner_user_id: Any) -> Any:
        return SimpleNamespace(id=session_id, workspace_id=None, last_active_bin_ids=[])

    async def fake_prepare(_session: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(
            chat_session=SimpleNamespace(id=session_id, workspace_id=None),
            graph_runtime=SimpleNamespace(checkpointer=None),
            selected_bin_ids=[],
            selected_bins=[],
            conversation_history=[],
            memory_context=[],
        )

    async def fake_persist(_session: Any, **kwargs: Any) -> Any:
        persisted_stream_events.extend(kwargs["stream_events"])
        return SimpleNamespace()

    async def fake_graph(**_kwargs: Any):
        for idx in range(10):
            sessions_open_during_tokens.append(active_sessions)
            yield "custom", {"type": "token", "text": f"word{idx} "}
        yield "values", GraphState(user_query="hi", final_answer="final response").model_dump(mode="json")

    monkeypatch.setattr(chat_routes, "SessionLocal", lambda: _TrackingSession())
    monkeypatch.setattr(chat_routes, "require_session_owner", fake_require_owner)
    monkeypatch.setattr(chat_routes, "prepare_chat_turn", fake_prepare)
    monkeypatch.setattr(chat_routes, "persist_chat_turn_result", fake_persist)
    monkeypatch.setattr(chat_routes, "stream_self_rag_graph", fake_graph)

    response = await chat_routes.create_chat_turn(
        session_id=session_id,
        payload=chat_routes.ChatTurnRequest(message="hi"),
        current_user=SimpleNamespace(id=user_id, clerk_user_id="u-sse", email="sse@example.com"),  # type: ignore[arg-type]
        last_event_id=None,
    )
    body = "".join([part.decode() if isinstance(part, bytes) else part async for part in response.body_iterator])

    # Zero DB sessions may be held open while the LLM stream yields tokens.
    assert sessions_open_during_tokens == [0] * 10
    assert active_sessions == 0

    # Live SSE contains token deltas, while persisted JSONB contains only compact terminal events.
    assert "event: token" in body
    assert "word0 " in body
    assert [e["event"] for e in persisted_stream_events] == ["citations", "done"]


def test_request_context_middleware_is_pure_asgi_and_sets_headers() -> None:
    assert not issubclass(RequestContextMiddleware, BaseHTTPMiddleware)

    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)

    @app.get("/check")
    async def check(request: Request) -> dict[str, Any]:
        ctx = get_request_context()
        return {"state_req_id": request.state.request_id, "ctx_req_id": ctx["request_id"]}

    @app.get("/stream")
    async def stream() -> StreamingResponse:
        async def _gen():
            yield "data: chunk1\n\n"
            yield "data: chunk2\n\n"

        return StreamingResponse(_gen(), media_type="text/event-stream")

    with TestClient(app) as client:
        res = client.get("/check", headers={"x-request-id": "req-123"})
        assert res.status_code == 200
        assert res.headers["x-request-id"] == "req-123"
        assert "x-response-time-ms" in res.headers
        assert res.json() == {"state_req_id": "req-123", "ctx_req_id": "req-123"}

        sse = client.get("/stream")
        assert sse.status_code == 200
        assert sse.headers["x-request-id"]
        assert "data: chunk1" in sse.text
        assert "data: chunk2" in sse.text


@pytest.mark.asyncio
async def test_persist_stream_error_advances_cursor_past_live_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import asynccontextmanager

    from app.api.v1.routes import chat as chat_routes
    from app.models.chat_message import ChatMessage

    msg_id = uuid4()
    record = SimpleNamespace(
        id=msg_id,
        provider_metadata={
            "stream": {
                "status": "running",
                "cursor_max": f"{msg_id}:2",
                "events": [
                    {"id": f"{msg_id}:1", "event": "thinking", "data": {}, "ts": "2026-12-11T00:00:00Z"},
                    {"id": f"{msg_id}:2", "event": "thinking", "data": {}, "ts": "2026-12-11T00:00:01Z"},
                ],
            }
        },
        updated_at=None,
    )

    class _FakeSession:
        async def get(self, model: Any, pk: Any) -> Any:
            return record if model is ChatMessage and pk == msg_id else None

        async def commit(self) -> None:
            return None

    @asynccontextmanager
    async def _fake_session_local():
        yield _FakeSession()

    monkeypatch.setattr(chat_routes, "SessionLocal", _fake_session_local)
    err_event = chat_routes._error_event(event_id="", code="upstream_timeout", message="Timed out")
    persisted = await chat_routes._persist_stream_error(msg_id, err_event, min_sequence=25)
    assert persisted.id == f"{msg_id}:25"
    assert record.provider_metadata["stream"]["cursor_max"] == f"{msg_id}:25"
