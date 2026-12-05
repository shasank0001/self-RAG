from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies.security import guard_text_payload
from app.api.middleware.request_context import bind_request_context
from app.auth.dependencies import get_current_user
from app.core.config import get_settings
from app.core.errors import AppError, BadRequestError
from app.db.session import SessionLocal, get_db_session
from app.models.chat_message import ChatMessage, MessageRole, RetrievalMode
from app.models.user import User
from app.observability.events import LogEvent
from app.pipeline.graph import stream_self_rag_graph
from app.pipeline.state import GraphState, NodeOutcome
from app.services.authorization import require_session_owner, validate_session_bins
from app.services.chat_service import persist_chat_turn_result, prepare_chat_turn, run_chat_turn
from app.services.retrieval.filters import RetrievalFilters

router = APIRouter(prefix="/chat", tags=["chat"])
logger = logging.getLogger(__name__)
_background_stream_tasks: set[asyncio.Task[None]] = set()
_ACCESS_CHECK_INTERVAL_SECONDS = 1.0


async def shutdown_chat_streams() -> None:
    tasks = list(_background_stream_tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


THINKING_LABELS: dict[str, str] = {
    "retrieval_decision": "Selecting retrieval mode",
    "retrieval": "Searching selected bins",
    "relevance_grader": "Checking evidence relevance",
    "query_rewriter": "Rewriting search query",
    "answer_generator": "Drafting answer",
    "hallucination_grader": "Verifying grounding",
}


class StreamEvent(BaseModel):
    id: str
    event: str
    data: dict[str, Any]
    ts: str


class ChatTurnRequest(BaseModel):
    message: str | None = Field(default=None, min_length=1)
    bin_ids: list[UUID] | None = Field(default=None, max_length=500)
    cursor: str | None = Field(default=None, max_length=200)
    retrieval_filters: RetrievalFilters | None = None
    delegate_peer_id: UUID | None = None
    approve_delegation: bool = False


class ChatTurnResponse(BaseModel):
    message_id: UUID
    session_id: UUID
    content: str
    retrieval_mode: str
    citations: list[dict]
    bin_ids_used: list[UUID]
    provider_metadata: dict
    prompt_versions: dict[str, str]


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _chunk_text(content: str, *, size: int = 28) -> list[str]:
    cleaned = content or ""
    if not cleaned:
        return []
    return [cleaned[index : index + size] for index in range(0, len(cleaned), size)]


def _sequence_events(
    *,
    assistant_message_id: UUID,
    events: list[StreamEvent],
    start_sequence: int = 1,
) -> list[StreamEvent]:
    assigned: list[StreamEvent] = []
    for offset, event in enumerate(events):
        assigned.append(
            StreamEvent(
                id=f"{assistant_message_id}:{start_sequence + offset}",
                event=event.event,
                data=event.data,
                ts=event.ts,
            )
        )
    return assigned


def _build_provider_metadata(
    graph_state: GraphState,
    *,
    thinking_steps: list[dict[str, Any]],
) -> dict[str, Any]:
    metadata = {
        "chosen_provider": graph_state.chosen_provider,
        "chosen_model": graph_state.chosen_model,
        "provider_trace": [item.model_dump(mode="json") for item in graph_state.provider_trace],
        "edge_transitions": graph_state.edge_transitions,
    }
    if thinking_steps:
        metadata["thinking_steps"] = [dict(item) for item in thinking_steps]
    return metadata


def _done_payload(
    *,
    assistant_message_id: UUID,
    session_id: UUID,
    graph_state: GraphState,
    thinking_steps: list[dict[str, Any]],
) -> dict[str, Any]:
    retrieval_mode = graph_state.retrieval_mode or RetrievalMode.PARAMETRIC
    return {
        "message_id": str(assistant_message_id),
        "session_id": str(session_id),
        "content": graph_state.final_answer or "",
        "retrieval_mode": retrieval_mode.value if hasattr(retrieval_mode, "value") else str(retrieval_mode),
        "citations": [item.model_dump(mode="json") for item in graph_state.citations],
        "bin_ids_used": [str(item) for item in graph_state.bin_ids_used],
        "provider_metadata": _build_provider_metadata(graph_state, thinking_steps=thinking_steps),
        "prompt_versions": {str(key): str(value) for key, value in graph_state.prompt_versions.items()},
    }


def _build_post_graph_events(
    *,
    assistant_message_id: UUID,
    session_id: UUID,
    graph_state: GraphState,
    thinking_steps: list[dict[str, Any]],
    heartbeat_interval_ms: int,
    start_sequence: int,
    emit_tokens: bool = True,
) -> list[StreamEvent]:
    done_payload = _done_payload(
        assistant_message_id=assistant_message_id,
        session_id=session_id,
        graph_state=graph_state,
        thinking_steps=thinking_steps,
    )
    events: list[StreamEvent] = []
    if emit_tokens:
        for chunk in _chunk_text(graph_state.final_answer or ""):
            events.append(StreamEvent(id="", event="token", data={"text": chunk}, ts=_now_iso()))

    events.append(
        StreamEvent(
            id="",
            event="citations",
            data={
                "citations": done_payload["citations"],
                "retrieval_mode": done_payload["retrieval_mode"],
            },
            ts=_now_iso(),
        )
    )
    events.append(StreamEvent(id="", event="done", data=done_payload, ts=_now_iso()))
    return _sequence_events(
        assistant_message_id=assistant_message_id,
        events=events,
        start_sequence=start_sequence,
    )


def _legacy_chat_turn_response(assistant: ChatMessage) -> ChatTurnResponse:
    retrieval_mode = assistant.retrieval_mode.value if assistant.retrieval_mode is not None else RetrievalMode.PARAMETRIC.value
    citations_payload = assistant.citations if isinstance(assistant.citations, list) else []
    provider_metadata = assistant.provider_metadata if isinstance(assistant.provider_metadata, dict) else {}
    prompt_versions = assistant.prompt_versions if isinstance(assistant.prompt_versions, dict) else {}

    return ChatTurnResponse(
        message_id=assistant.id,
        session_id=assistant.session_id,
        content=assistant.content,
        retrieval_mode=retrieval_mode,
        citations=[dict(item) for item in citations_payload if isinstance(item, dict)],
        bin_ids_used=assistant.bin_ids_used,
        provider_metadata=provider_metadata,
        prompt_versions={str(key): str(value) for key, value in prompt_versions.items()},
    )


def _encode_sse(event: StreamEvent) -> str:
    envelope = {
        "id": event.id,
        "event": event.event,
        "data": event.data,
        "ts": event.ts,
    }
    return f"event: {event.event}\nid: {event.id}\ndata: {json.dumps(envelope)}\n\n"


def _error_event(*, event_id: str, code: str, message: str, details: dict[str, Any] | None = None) -> StreamEvent:
    return StreamEvent(
        id=event_id,
        event="error",
        data={
            "code": code,
            "message": message,
            "details": details or {},
        },
        ts=_now_iso(),
    )


def _cursor_parts(cursor: str) -> tuple[UUID, int]:
    if ":" not in cursor:
        raise ValueError("Cursor must be in '<assistant_message_id>:<sequence_number>' format")

    raw_message_id, raw_seq = cursor.split(":", 1)
    assistant_message_id = UUID(raw_message_id)
    sequence_number = int(raw_seq)
    if sequence_number < 0:
        raise ValueError("Cursor sequence number must be non-negative")
    return assistant_message_id, sequence_number


def _decode_stream_events(payload: object) -> list[StreamEvent]:
    if not isinstance(payload, list):
        raise ValueError("Stream payload is not a list")

    decoded: list[StreamEvent] = []
    for item in payload:
        if not isinstance(item, dict):
            raise ValueError("Stream payload item is not an object")
        decoded.append(StreamEvent.model_validate(item))
    return decoded


def _thinking_step_payload(
    *,
    step_id: str,
    node_name: str,
    status: str,
    detail: str,
    attempt: int,
    result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "step_id": step_id,
        "node_name": node_name,
        "label": THINKING_LABELS[node_name],
        "status": status,
        "detail": detail,
        "attempt": attempt,
    }

    provider_trace = result.get("provider_trace") if isinstance(result, dict) else None
    if isinstance(provider_trace, list):
        for item in reversed(provider_trace):
            if not isinstance(item, dict):
                continue
            if item.get("node_name") != node_name:
                continue
            provider = item.get("provider")
            model = item.get("model")
            if provider:
                payload["provider"] = str(provider)
            if model:
                payload["model"] = str(model)
            break

    return payload


def _thinking_started_detail(node_name: str) -> str:
    if node_name == "retrieval_decision":
        return "Checking whether retrieval is needed."
    if node_name == "retrieval":
        return "Searching the active bins for evidence."
    if node_name == "relevance_grader":
        return "Filtering the most relevant evidence."
    if node_name == "query_rewriter":
        return "Preparing a tighter search query."
    if node_name == "answer_generator":
        return "Composing the assistant response."
    if node_name == "hallucination_grader":
        return "Running a grounding check on the draft."
    return "Running this step."


def _thinking_completed_detail(node_name: str, result: dict[str, Any]) -> str:
    if node_name == "retrieval_decision":
        next_step = result.get("next_step")
        if next_step == NodeOutcome.RETRIEVE:
            return "Selected grounded retrieval."
        return "Selected direct answer generation."
    if node_name == "retrieval":
        docs = result.get("retrieved_documents")
        if isinstance(docs, list):
            return f"Found {len(docs)} document(s) to inspect."
        return "Search completed."
    if node_name == "relevance_grader":
        docs = result.get("relevant_documents")
        if isinstance(docs, list):
            return f"Kept {len(docs)} relevant document(s)."
        return "Evidence review completed."
    if node_name == "query_rewriter":
        rewritten_query = result.get("rewritten_query")
        if isinstance(rewritten_query, str) and rewritten_query.strip():
            return "Prepared another retrieval pass."
        return "Rewrite step completed."
    if node_name == "answer_generator":
        retrieval_mode = result.get("retrieval_mode")
        if retrieval_mode is not None and hasattr(retrieval_mode, "value"):
            retrieval_mode = retrieval_mode.value
        if retrieval_mode == "grounded":
            return "Drafted a grounded answer."
        return "Drafted a parametric answer."
    if node_name == "hallucination_grader":
        next_step = result.get("next_step")
        if next_step == NodeOutcome.REGENERATE:
            return "Requested another answer pass."
        return "Grounding check passed."
    return "Step completed."


def _thinking_failed_detail(node_name: str, result: dict[str, Any]) -> str:
    error = result.get("error")
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message.strip():
            return message
    return f"{THINKING_LABELS[node_name]} failed."


def _task_to_thinking_event(
    *,
    assistant_message_id: UUID,
    sequence_number: int,
    task_payload: dict[str, Any],
    task_attempts: dict[str, int],
    task_context: dict[str, dict[str, Any]],
) -> StreamEvent | None:
    node_name = task_payload.get("name")
    if not isinstance(node_name, str) or node_name not in THINKING_LABELS:
        return None

    task_id = task_payload.get("id")
    if not isinstance(task_id, str):
        return None

    event_ts = _now_iso()
    if "result" not in task_payload and "error" not in task_payload:
        attempt = task_attempts.get(node_name, 0) + 1
        task_attempts[node_name] = attempt
        step_id = f"{node_name}:{attempt}"
        task_context[task_id] = {"attempt": attempt, "step_id": step_id}
        payload = _thinking_step_payload(
            step_id=step_id,
            node_name=node_name,
            status="started",
            detail=_thinking_started_detail(node_name),
            attempt=attempt,
        )
        return StreamEvent(id=f"{assistant_message_id}:{sequence_number}", event="thinking", data=payload, ts=event_ts)

    context = task_context.get(task_id, {})
    attempt = int(context.get("attempt", task_attempts.get(node_name, 1)))
    step_id = str(context.get("step_id", f"{node_name}:{attempt}"))
    result = task_payload.get("result")
    result_payload = result if isinstance(result, dict) else {}
    error = task_payload.get("error")
    status_name = "failed" if error is not None else "completed"
    detail = (
        _thinking_failed_detail(node_name, result_payload)
        if status_name == "failed"
        else _thinking_completed_detail(node_name, result_payload)
    )
    payload = _thinking_step_payload(
        step_id=step_id,
        node_name=node_name,
        status=status_name,
        detail=detail,
        attempt=attempt,
        result=result_payload,
    )
    return StreamEvent(id=f"{assistant_message_id}:{sequence_number}", event="thinking", data=payload, ts=event_ts)


def _event_sequence(event: StreamEvent | dict[str, Any]) -> int:
    raw_id = event.id if isinstance(event, StreamEvent) else str(event.get("id") or "")
    try:
        _, seq = _cursor_parts(raw_id)
        return seq
    except (ValueError, TypeError):
        return 0


async def _load_resume_events(
    session: AsyncSession,
    *,
    current_user: User,
    session_id: UUID,
    cursor: str,
) -> list[StreamEvent]:
    try:
        assistant_message_id, sequence_number = _cursor_parts(cursor)
    except (ValueError, TypeError) as exc:
        raise BadRequestError(code="cursor_invalid", message="Resume cursor is invalid") from exc

    result = await session.execute(
        select(ChatMessage).where(
            ChatMessage.id == assistant_message_id,
            ChatMessage.session_id == session_id,
            ChatMessage.user_id == current_user.id,
            ChatMessage.role == MessageRole.ASSISTANT,
        ).execution_options(populate_existing=True)
    )
    assistant_message = result.scalar_one_or_none()
    if assistant_message is None:
        raise BadRequestError(code="cursor_invalid", message="Resume cursor is stale or invalid")

    chat_session = await require_session_owner(session, session_id=session_id, owner_user_id=current_user.id)
    if getattr(chat_session, "workspace_id", None) is not None:
        await validate_session_bins(session, user_id=current_user.id, bin_ids=assistant_message.bin_ids_used,
            workspace_id=chat_session.workspace_id)

    metadata = assistant_message.provider_metadata if isinstance(assistant_message.provider_metadata, dict) else {}
    stream_payload = metadata.get("stream")
    if not isinstance(stream_payload, dict):
        raise BadRequestError(code="cursor_invalid", message="Resume cursor is stale or invalid")

    try:
        events = _decode_stream_events(stream_payload.get("events"))
    except ValueError as exc:
        raise BadRequestError(code="cursor_invalid", message="Resume cursor is stale or invalid") from exc

    max_sequence = max((_event_sequence(item) for item in events), default=0)
    running = stream_payload.get("status") == "running"
    if running and assistant_message.updated_at is not None and (datetime.now(UTC) - assistant_message.updated_at).total_seconds() >= 120:
        max_sequence += 1
        event = _error_event(event_id=f"{assistant_message_id}:{max_sequence}", code="stream_interrupted", message="The server stopped before this turn finished")
        events.append(event)
        assistant_message.provider_metadata = {**metadata, "stream": {
            **stream_payload, "status": "failed", "events": [item.model_dump(mode="json") for item in events],
        }}
        running = False

    if not events and not running:
        raise BadRequestError(code="cursor_invalid", message="Resume cursor is stale or invalid")

    if sequence_number > max_sequence or (sequence_number == max_sequence and not running):
        raise BadRequestError(code="cursor_invalid", message="Resume cursor is stale or invalid")

    await session.commit()
    return [item for item in events if _event_sequence(item) > sequence_number]


async def _persist_stream_error(message_id: UUID, event: StreamEvent) -> StreamEvent:
    try:
        async with SessionLocal() as session:
            result = await session.execute(select(ChatMessage).where(ChatMessage.id == message_id))
            record = result.scalar_one_or_none()
            if record is not None:
                events = list(record.provider_metadata.get("stream", {}).get("events", []))
                next_seq = max((_event_sequence(item) for item in events), default=0) + 1
                event = event.model_copy(update={"id": f"{message_id}:{next_seq}"})
                record.provider_metadata = {**record.provider_metadata, "stream": {
                    "status": "failed", "events": [*events, event.model_dump(mode="json")],
                }}
                await session.commit()
    except Exception:
        logger.exception("Unable to persist failed stream", extra={"assistant_message_id": str(message_id)})
    return event


@router.post(
    "/sessions/{session_id}/message",
    status_code=status.HTTP_200_OK,
    summary="Run and stream a chat turn",
    description="Runs Self-RAG graph for a user message and streams SSE events (`thinking`, `token`, `draft_reset`, `citations`, `done`, `heartbeat`, `error`).",
)
async def create_chat_turn(
    session_id: UUID,
    payload: ChatTurnRequest,
    current_user: User = Depends(get_current_user),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
):
    settings = get_settings()
    heartbeat_interval_ms = max(settings.chat_stream_heartbeat_interval_ms, 1)
    current_user_id = current_user.id

    assistant_message_id = uuid4()
    company_stream = False
    last_access_check_at = 0.0

    async def produce() -> AsyncIterator[str]:
        nonlocal company_stream
        assistant_record: ChatMessage | None = None
        try:
            with bind_request_context(chat_id=str(session_id)):
                logger.info(LogEvent.SSE_STREAM_STARTED, extra={"chat_id": str(session_id)})
                async with SessionLocal() as stream_session:
                    stream_user = User(id=current_user_id, clerk_user_id=current_user.clerk_user_id, email=current_user.email)
                    owned_session = await require_session_owner(stream_session, session_id=session_id, owner_user_id=current_user_id)
                    company_stream = getattr(owned_session, "workspace_id", None) is not None
                    effective_cursor = payload.cursor or last_event_id

                    if effective_cursor:
                        logger.info(
                            LogEvent.SSE_STREAM_RESUMED,
                            extra={"chat_id": str(session_id), "cursor": effective_cursor},
                        )
                        idle_seconds = 0.0
                        while True:
                            replay_events = await _load_resume_events(
                                stream_session, current_user=stream_user, session_id=session_id, cursor=effective_cursor,
                            )
                            for item in replay_events:
                                yield _encode_sse(item)
                                effective_cursor = item.id
                                if item.event in {"done", "error"}:
                                    return
                            idle_seconds = 0.0 if replay_events else idle_seconds + 0.25
                            if idle_seconds >= 120:
                                raise BadRequestError(code="stream_interrupted", message="The unfinished turn was interrupted; send a new message")
                            await asyncio.sleep(0.25)

                    if payload.message is None or not payload.message.strip():
                        raise BadRequestError(code="message_required", message="Message is required when cursor is not provided")
                    guard_text_payload(text=payload.message, field_name="message")

                    prepared_turn = await prepare_chat_turn(
                        stream_session,
                        current_user=stream_user,
                        session_id=session_id,
                        user_message=payload.message,
                        active_bin_ids=payload.bin_ids,
                    )

                    assistant_record = ChatMessage(
                        id=assistant_message_id, session_id=session_id, user_id=current_user_id,
                        role=MessageRole.ASSISTANT, content="", bin_ids_used=prepared_turn.selected_bin_ids,
                        created_at=datetime.now(UTC),
                        retrieval_mode=None, citations=[], prompt_versions={},
                        provider_metadata={"stream": {"events": [], "status": "running"}},
                    )
                    stream_session.add(assistant_record)
                    await stream_session.commit()
                    next_sequence = 1
                    streamed_events: list[StreamEvent] = []
                    thinking_steps: list[dict[str, Any]] = []
                    live_tokens_emitted = False
                    task_attempts: dict[str, int] = {}
                    task_context: dict[str, dict[str, Any]] = {}
                    last_graph_state_payload: dict[str, Any] | None = None

                    stream_kwargs: dict[str, Any] = {
                        "runtime": prepared_turn.graph_runtime,
                        "user_query": payload.message,
                        "selected_bins": prepared_turn.selected_bins,
                    }
                    history = getattr(prepared_turn, "conversation_history", [])
                    if history:
                        stream_kwargs["conversation_history"] = history
                    memories = list(getattr(prepared_turn, "memory_context", []))
                    if payload.delegate_peer_id is not None:
                        from app.a2a.chat_delegation import (
                            execute_chat_peer_delegation,
                            load_accessible_peer_for_chat,
                        )

                        peer = await load_accessible_peer_for_chat(
                            stream_session,
                            peer_id=payload.delegate_peer_id,
                            user_id=current_user_id,
                            workspace_id=getattr(prepared_turn.chat_session, "workspace_id", None),
                        )
                        if peer.require_approval and not payload.approve_delegation:
                            handoff_event = StreamEvent(
                                id=f"{assistant_message_id}:{next_sequence}",
                                event="agent_handoff",
                                data={
                                    "id": f"a2a-approval-{peer.id}",
                                    "agent_name": peer.name,
                                    "status": "awaiting_approval",
                                    "detail": f"Approval required before sending this request to {peer.name}.",
                                },
                                ts=_now_iso(),
                            )
                            next_sequence += 1
                            streamed_events.append(handoff_event)
                            yield _encode_sse(handoff_event)

                            approval_prompt = (
                                f"Approval required before delegating this request to external A2A agent **{peer.name}**. "
                                "Click **Approve & delegate** below to confirm."
                            )
                            done_event = StreamEvent(
                                id=f"{assistant_message_id}:{next_sequence}",
                                event="done",
                                data={
                                    "message_id": str(assistant_message_id),
                                    "session_id": str(session_id),
                                    "content": approval_prompt,
                                    "retrieval_mode": "parametric",
                                    "citations": [],
                                    "bin_ids_used": [str(bid) for bid in prepared_turn.selected_bin_ids],
                                    "provider_metadata": {
                                        "a2a_approval_required": {
                                            "peer_id": str(peer.id),
                                            "peer_name": peer.name,
                                            "original_message": payload.message,
                                        },
                                        "stream": {
                                            "events": [item.model_dump(mode="json") for item in streamed_events],
                                            "status": "completed",
                                        },
                                    },
                                    "prompt_versions": {},
                                },
                                ts=_now_iso(),
                            )
                            streamed_events.append(done_event)
                            assistant_record.content = approval_prompt
                            assistant_record.retrieval_mode = RetrievalMode.PARAMETRIC
                            assistant_record.citations = []
                            assistant_record.provider_metadata = done_event.data["provider_metadata"]
                            await stream_session.commit()
                            yield _encode_sse(done_event)
                            return

                        call_id = f"a2a-{uuid4().hex[:10]}"
                        tool_call_event = StreamEvent(
                            id=f"{assistant_message_id}:{next_sequence}",
                            event="tool_call",
                            data={
                                "id": call_id,
                                "name": f"a2a:{peer.name}",
                                "arguments": {"peer": peer.name, "prompt": payload.message[:200]},
                            },
                            ts=_now_iso(),
                        )
                        next_sequence += 1
                        streamed_events.append(tool_call_event)
                        handoff_start = StreamEvent(
                            id=f"{assistant_message_id}:{next_sequence}",
                            event="agent_handoff",
                            data={
                                "id": call_id,
                                "agent_name": peer.name,
                                "status": "running",
                                "detail": f"Delegating query to {peer.name}…",
                            },
                            ts=_now_iso(),
                        )
                        next_sequence += 1
                        streamed_events.append(handoff_start)
                        assistant_record.provider_metadata = {
                            "stream": {
                                "events": [item.model_dump(mode="json") for item in streamed_events],
                                "status": "running",
                            }
                        }
                        await stream_session.commit()
                        yield _encode_sse(tool_call_event)
                        yield _encode_sse(handoff_start)

                        outcome = await execute_chat_peer_delegation(
                            stream_session,
                            peer=peer,
                            user_id=current_user_id,
                            workspace_id=getattr(prepared_turn.chat_session, "workspace_id", None),
                            prompt=payload.message,
                            settings=settings,
                        )
                        tool_res_event = StreamEvent(
                            id=f"{assistant_message_id}:{next_sequence}",
                            event="tool_result",
                            data={
                                "id": call_id,
                                "name": f"a2a:{peer.name}",
                                "status": outcome.status,
                                "summary": outcome.summary,
                            },
                            ts=_now_iso(),
                        )
                        next_sequence += 1
                        streamed_events.append(tool_res_event)
                        handoff_end = StreamEvent(
                            id=f"{assistant_message_id}:{next_sequence}",
                            event="agent_handoff",
                            data={
                                "id": f"{call_id}-done",
                                "agent_name": peer.name,
                                "status": "completed" if outcome.status == "ok" else "failed",
                                "detail": outcome.summary,
                            },
                            ts=_now_iso(),
                        )
                        next_sequence += 1
                        streamed_events.append(handoff_end)
                        assistant_record.provider_metadata = {
                            "stream": {
                                "events": [item.model_dump(mode="json") for item in streamed_events],
                                "status": "running",
                            }
                        }
                        await stream_session.commit()
                        yield _encode_sse(tool_res_event)
                        yield _encode_sse(handoff_end)

                        if outcome.status == "ok" and outcome.text:
                            memories.append(
                                f"[External A2A Agent '{peer.name}' Response] {outcome.text[:1500]}"
                            )

                    if memories:
                        stream_kwargs["memory_context"] = memories
                    if payload.retrieval_filters and not payload.retrieval_filters.is_empty():
                        stream_kwargs["retrieval_filters"] = payload.retrieval_filters
                    if getattr(prepared_turn.graph_runtime, "checkpointer", None) is not None:
                        stream_kwargs["thread_id"] = session_id

                    async for mode, data in stream_self_rag_graph(**stream_kwargs):
                        if getattr(prepared_turn.chat_session, "workspace_id", None) is not None:
                            await check_delivery_access(force=(mode in {"tasks", "values"}))
                        if mode == "values" and isinstance(data, dict):
                            last_graph_state_payload = data
                            continue
                        if mode == "custom" and isinstance(data, dict):
                            event_type = str(data.get("type") or "")
                            if event_type == "draft_reset":
                                streamed_events = [item for item in streamed_events if item.event != "token"]
                                live_tokens_emitted = False
                                reset_event = StreamEvent(
                                    id=f"{assistant_message_id}:{next_sequence}",
                                    event="draft_reset",
                                    data={
                                        "attempt": int(data.get("attempt") or 2),
                                        "reason": str(data.get("reason") or "hallucination_retry"),
                                    },
                                    ts=_now_iso(),
                                )
                                next_sequence += 1
                                streamed_events.append(reset_event)
                                assistant_record.provider_metadata = {
                                    "stream": {
                                        "events": [item.model_dump(mode="json") for item in streamed_events],
                                        "status": "running",
                                    }
                                }
                                await stream_session.commit()
                                yield _encode_sse(reset_event)
                            elif event_type == "token" and data.get("text"):
                                live_tokens_emitted = True
                                token_event = StreamEvent(
                                    id=f"{assistant_message_id}:{next_sequence}",
                                    event="token",
                                    data={"text": str(data["text"])},
                                    ts=_now_iso(),
                                )
                                next_sequence += 1
                                streamed_events.append(token_event)
                                yield _encode_sse(token_event)
                            elif event_type in {"tool_call", "tool_result", "agent_handoff"}:
                                custom_event = StreamEvent(
                                    id=f"{assistant_message_id}:{next_sequence}",
                                    event=event_type,
                                    data={k: v for k, v in data.items() if k != "type"},
                                    ts=_now_iso(),
                                )
                                next_sequence += 1
                                streamed_events.append(custom_event)
                                assistant_record.provider_metadata = {
                                    "stream": {
                                        "events": [item.model_dump(mode="json") for item in streamed_events],
                                        "status": "running",
                                    }
                                }
                                await stream_session.commit()
                                yield _encode_sse(custom_event)
                            continue
                        if mode != "tasks" or not isinstance(data, dict):
                            continue

                        thinking_event = _task_to_thinking_event(
                            assistant_message_id=assistant_message_id,
                            sequence_number=next_sequence,
                            task_payload=data,
                            task_attempts=task_attempts,
                            task_context=task_context,
                        )
                        if thinking_event is None:
                            continue

                        next_sequence += 1
                        streamed_events.append(thinking_event)
                        thinking_steps.append({**thinking_event.data, "ts": thinking_event.ts})
                        assistant_record.provider_metadata = {"stream": {
                            "events": [item.model_dump(mode="json") for item in streamed_events], "status": "running",
                        }}
                        await stream_session.commit()
                        yield _encode_sse(thinking_event)

                    if last_graph_state_payload is None:
                        raise BadRequestError(code="stream_empty", message="Graph produced no terminal state")

                    graph_state = GraphState.model_validate(last_graph_state_payload)
                    post_graph_events = _build_post_graph_events(
                        assistant_message_id=assistant_message_id,
                        session_id=session_id,
                        graph_state=graph_state,
                        thinking_steps=thinking_steps,
                        heartbeat_interval_ms=heartbeat_interval_ms,
                        start_sequence=next_sequence,
                        emit_tokens=not live_tokens_emitted,
                    )
                    all_events = streamed_events + post_graph_events

                    await persist_chat_turn_result(
                        stream_session,
                        current_user=stream_user,
                        session_id=session_id,
                        prepared_turn=prepared_turn,
                        graph_state=graph_state,
                        assistant_message_id=assistant_message_id,
                        thinking_steps=thinking_steps,
                        stream_events=[item.model_dump(mode="json") for item in all_events],
                        assistant_record=assistant_record,
                    )

                    for item in post_graph_events:
                        await asyncio.sleep(0)
                        yield _encode_sse(item)
                        if item.event == "done":
                            logger.info(
                                LogEvent.SSE_STREAM_DONE,
                                extra={"chat_id": str(session_id), "assistant_message_id": item.id.split(":", 1)[0]},
                            )
        except asyncio.CancelledError:
            if assistant_record is not None:
                await _persist_stream_error(assistant_message_id, _error_event(event_id="", code="stream_interrupted", message="The server stopped before this turn finished"))
            return
        except AppError as exc:
            logger.warning(
                LogEvent.SSE_STREAM_ERROR,
                extra={"chat_id": str(session_id), "error_code": exc.code, "reason": exc.message},
            )
            event_id = payload.cursor or last_event_id or "error:0"
            event = _error_event(event_id=event_id, code=exc.code, message=exc.message, details=exc.details)
            if assistant_record is not None:
                event = await _persist_stream_error(assistant_message_id, event)
            yield _encode_sse(event)
        except Exception:  # noqa: BLE001
            logger.exception(LogEvent.SSE_STREAM_ERROR, extra={"chat_id": str(session_id)})
            event_id = payload.cursor or last_event_id or "error:0"
            event = _error_event(event_id=event_id, code="stream_unexpected_error", message="Unexpected stream failure")
            if assistant_record is not None:
                event = await _persist_stream_error(assistant_message_id, event)
            yield _encode_sse(event)

    async def check_delivery_access(*, force: bool = False) -> None:
        nonlocal last_access_check_at
        if not company_stream:
            return
        now = time.monotonic()
        if not force and last_access_check_at > 0.0 and (now - last_access_check_at) < _ACCESS_CHECK_INTERVAL_SECONDS:
            return
        async with SessionLocal() as access_session:
            chat_session = await require_session_owner(access_session, session_id=session_id, owner_user_id=current_user_id)
            if getattr(chat_session, "workspace_id", None) is not None:
                resume_cursor = payload.cursor or last_event_id
                if resume_cursor:
                    try:
                        message_id, _ = _cursor_parts(resume_cursor)
                    except (ValueError, TypeError):
                        raise BadRequestError(code="cursor_invalid", message="Resume cursor is invalid") from None
                else:
                    message_id = assistant_message_id
                record = await access_session.get(ChatMessage, message_id)
                if record is not None:
                    await validate_session_bins(access_session, user_id=current_user_id,
                        bin_ids=record.bin_ids_used, workspace_id=chat_session.workspace_id)
        last_access_check_at = time.monotonic()

    async def generate() -> AsyncIterator[str]:
        queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=256)

        async def pump() -> None:
            try:
                async for frame in produce():
                    await queue.put(frame)
            finally:
                await queue.put(None)

        task = asyncio.create_task(pump(), name=f"chat-turn-{assistant_message_id}")
        _background_stream_tasks.add(task)
        task.add_done_callback(_background_stream_tasks.discard)
        cursor = payload.cursor or last_event_id or f"{assistant_message_id}:0"
        try:
            while True:
                try:
                    frame = await asyncio.wait_for(queue.get(), heartbeat_interval_ms / 1000)
                except asyncio.TimeoutError:
                    try:
                        await check_delivery_access(force=True)
                    except AppError:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                        yield _encode_sse(_error_event(event_id=cursor, code="access_changed",
                            message="Access changed. Refresh your workspace before continuing."))
                        return
                    yield _encode_sse(StreamEvent(id=cursor, event="heartbeat", data={"status": "alive"}, ts=_now_iso()))
                    continue
                if frame is None:
                    await task
                    return
                cursor = frame.split("\nid: ", 1)[1].split("\n", 1)[0]
                is_token_frame = frame.startswith("event: token\n")
                try:
                    await check_delivery_access(force=not is_token_frame)
                except AppError:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    yield _encode_sse(_error_event(event_id=cursor, code="access_changed",
                        message="Access changed. Refresh your workspace before continuing."))
                    return
                yield frame
        finally:
            # Replay is disposable; the original producer survives client disconnects.
            if payload.cursor or last_event_id:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post(
    "/sessions/{session_id}/message-sync",
    response_model=ChatTurnResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Run a chat turn (sync)",
    description="Compatibility endpoint for non-streaming clients. Runs Self-RAG and returns a finalized assistant payload.",
)
async def create_chat_turn_sync(
    session_id: UUID,
    payload: ChatTurnRequest,
    session: AsyncSession = Depends(get_db_session),
    current_user: User = Depends(get_current_user),
) -> ChatTurnResponse:
    if payload.message is None or not payload.message.strip():
        raise BadRequestError(code="message_required", message="Message is required")
    guard_text_payload(text=payload.message, field_name="message")

    run_kwargs: dict[str, Any] = {
        "current_user": current_user,
        "session_id": session_id,
        "user_message": payload.message,
        "active_bin_ids": payload.bin_ids,
    }
    if payload.retrieval_filters is not None and not payload.retrieval_filters.is_empty():
        run_kwargs["retrieval_filters"] = payload.retrieval_filters
    result = await run_chat_turn(session, **run_kwargs)
    return _legacy_chat_turn_response(result.assistant_message)
