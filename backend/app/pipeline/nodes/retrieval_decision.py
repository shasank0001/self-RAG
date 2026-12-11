from __future__ import annotations

import inspect

from app.pipeline.prompts.registry import PromptRegistry
from app.pipeline.state import (
    GraphState,
    NodeOutcome,
    ProviderMessage,
    QueryPlanMode,
    RetrievalDecisionPayload,
    RetrievalMode,
    SelectedBin,
)
from app.pipeline.utils import parse_model_from_text
from app.router.llm_router import LLMRouter

_MAX_SUB_QUERIES = 3
_MAX_HISTORY_TURNS = 4
_MAX_HISTORY_CHARS = 240
_MAX_BIN_DESC_CHARS = 200


def _format_bins_context(selected_bins: list[SelectedBin]) -> str:
    if not selected_bins:
        return "(none)"
    lines: list[str] = []
    for item in selected_bins:
        desc = " ".join((item.description or "").split())[:_MAX_BIN_DESC_CHARS]
        if desc:
            lines.append(f"- {item.title}: {desc}")
        else:
            lines.append(f"- {item.title}")
    return "\n".join(lines)


def _format_history_context(history: list[ProviderMessage]) -> str:
    relevant = [
        msg
        for msg in history
        if msg.role in {"user", "assistant"} and msg.content.strip()
    ][-_MAX_HISTORY_TURNS:]
    if not relevant:
        return "(none)"
    lines: list[str] = []
    for msg in relevant:
        snippet = " ".join(msg.content.strip().split())[:_MAX_HISTORY_CHARS]
        lines.append(f"{msg.role}: {snippet}")
    return "\n".join(lines)


def _normalize_sub_queries(raw_sub_queries: list[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in raw_sub_queries:
        text = " ".join(str(item).strip().split())
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(text)
        if len(cleaned) >= _MAX_SUB_QUERIES:
            break
    return cleaned


async def retrieval_decision_node(
    state: GraphState,
    *,
    router: LLMRouter,
    prompt_registry: PromptRegistry,
) -> dict:
    if not state.selected_bins:
        return {
            "next_step": NodeOutcome.SKIP,
            "retrieval_mode": RetrievalMode.PARAMETRIC,
            "query_plan_mode": "skip",
            "sub_queries": [],
            "edge_transitions": [*state.edge_transitions, "retrieval_decision:skip_no_bins"],
        }

    prompt_spec, prompt = prompt_registry.render(
        "retrieval_decision",
        query=state.active_query,
        bins=_format_bins_context(state.selected_bins),
        history=_format_history_context(getattr(state, "conversation_history", []) or []),
    )

    call_kwargs: dict[str, object] = {
        "node_name": "retrieval_decision",
        "messages": [
            ProviderMessage(role="system", content=prompt),
            ProviderMessage(role="user", content=state.active_query),
        ],
    }
    call_params = inspect.signature(router.call_node).parameters
    if "response_format" in call_params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in call_params.values()
    ):
        call_kwargs["response_format"] = {"type": "json_object"}
    response = await router.call_node(**call_kwargs)  # type: ignore[arg-type]

    payload = parse_model_from_text(response.content, RetrievalDecisionPayload)

    plan_mode: QueryPlanMode
    sub_queries: list[str] = []
    if payload.decision == "skip":
        plan_mode = "skip"
        next_step = NodeOutcome.SKIP
        retrieval_mode = RetrievalMode.PARAMETRIC
        edge_label = "retrieval_decision:skip"
    elif payload.decision == "decompose":
        cleaned = _normalize_sub_queries(payload.sub_queries)
        if len(cleaned) >= 2:
            plan_mode = "decompose"
            sub_queries = cleaned
            edge_label = "retrieval_decision:decompose"
        else:
            plan_mode = "single"
            sub_queries = []
            edge_label = "retrieval_decision:single"
        next_step = NodeOutcome.RETRIEVE
        retrieval_mode = RetrievalMode.GROUNDED
    else:
        # Backward compatibility: treat both legacy "retrieve" and "single" identically.
        plan_mode = "single"
        next_step = NodeOutcome.RETRIEVE
        retrieval_mode = RetrievalMode.GROUNDED
        edge_label = f"retrieval_decision:{payload.decision}"

    return {
        "next_step": next_step,
        "retrieval_mode": retrieval_mode,
        "query_plan_mode": plan_mode,
        "sub_queries": sub_queries,
        "provider_trace": [*state.provider_trace, *response.trace],
        "prompt_versions": {
            **state.prompt_versions,
            prompt_spec.id: prompt_spec.version,
        },
        "edge_transitions": [*state.edge_transitions, edge_label],
    }
