from __future__ import annotations

from collections.abc import Callable

from app.core.pipeline_config import SelfRagConfig
from app.pipeline.prompts.registry import PromptRegistry
from app.pipeline.state import (
    STRICT_ABSTENTION_MESSAGE,
    GraphState,
    HallucinationGradePayload,
    NodeOutcome,
    ProviderMessage,
)
from app.pipeline.utils import parse_model_from_text
from app.router.llm_router import LLMRouter


def _build_context(documents) -> str:
    lines = []
    for index, item in enumerate(documents, start=1):
        lines.append(f"[{index}] {item.bin_title} | {item.item_name} | {item.chunk_id}")
        lines.append(item.chunk_text)
    return "\n\n".join(lines)


async def hallucination_grader_node(
    state: GraphState,
    *,
    router: LLMRouter,
    prompt_registry: PromptRegistry,
    pipeline_config: SelfRagConfig,
    on_draft_reset: Callable[[str], None] | None = None,
) -> dict:
    if not state.relevant_documents:
        return {
            "next_step": NodeOutcome.GENERATE,
            "grounded": False,
            "edge_transitions": [*state.edge_transitions, "hallucination_grader:skip_parametric"],
        }

    prompt_spec = prompt_registry.get("hallucination_grader")
    prompt = prompt_spec.template.format(
        query=state.user_query,
        answer=state.final_answer or "",
        context=_build_context(state.relevant_documents),
    )
    messages = [
        ProviderMessage(role="system", content=prompt),
        ProviderMessage(role="user", content=state.final_answer or ""),
    ]
    try:
        response = await router.call_node(
            node_name="hallucination_grader",
            messages=messages,
            response_format={"type": "json_object"},
        )
    except TypeError:
        response = await router.call_node(node_name="hallucination_grader", messages=messages)

    payload = parse_model_from_text(response.content, HallucinationGradePayload)
    max_retries = pipeline_config.pipeline.hallucination_max_retries

    if payload.grounded:
        return {
            "next_step": NodeOutcome.GENERATE,
            "grounded": True,
            "abstained": False,
            "provider_trace": [*state.provider_trace, *response.trace],
            "prompt_versions": {
                **state.prompt_versions,
                prompt_spec.id: prompt_spec.version,
            },
            "edge_transitions": [*state.edge_transitions, "hallucination_grader:grounded"],
            "hallucination_feedback": None,
        }

    retries = state.hallucination_retries + 1
    if retries > max_retries:
        if state.verification_mode == "strict":
            if on_draft_reset is not None:
                on_draft_reset("strict_abstention")
            return {
                "next_step": NodeOutcome.GENERATE,
                "grounded": False,
                "abstained": True,
                "final_answer": STRICT_ABSTENTION_MESSAGE,
                "citations": [],
                "used_citation_indices": [],
                "citation_pruned": False,
                "provider_trace": [*state.provider_trace, *response.trace],
                "prompt_versions": {
                    **state.prompt_versions,
                    prompt_spec.id: prompt_spec.version,
                },
                "edge_transitions": [*state.edge_transitions, "hallucination_grader:strict_abstained"],
                "hallucination_feedback": payload.reason or "Draft failed strict grounding verification.",
            }

        return {
            "next_step": NodeOutcome.GENERATE,
            "grounded": False,
            "abstained": False,
            "provider_trace": [*state.provider_trace, *response.trace],
            "prompt_versions": {
                **state.prompt_versions,
                prompt_spec.id: prompt_spec.version,
            },
            "edge_transitions": [*state.edge_transitions, "hallucination_grader:retry_cap_reached"],
            "hallucination_feedback": payload.reason or "Previous answer was not fully grounded.",
        }

    return {
        "next_step": NodeOutcome.REGENERATE,
        "grounded": False,
        "abstained": False,
        "hallucination_retries": retries,
        "provider_trace": [*state.provider_trace, *response.trace],
        "prompt_versions": {
            **state.prompt_versions,
            prompt_spec.id: prompt_spec.version,
        },
        "edge_transitions": [*state.edge_transitions, "hallucination_grader:regenerate"],
        "hallucination_feedback": payload.reason or "Previous answer introduced unsupported claims.",
    }
