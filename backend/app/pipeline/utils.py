from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, TypeVar

from pydantic import BaseModel, ValidationError

if TYPE_CHECKING:
    from app.pipeline.state import GraphState

ModelT = TypeVar("ModelT", bound=BaseModel)


def _extract_json_object(text: str) -> dict:
    stripped = text.strip()
    if not stripped:
        raise ValueError("Empty model response")

    try:
        loaded = json.loads(stripped)
    except json.JSONDecodeError:
        loaded = None

    if isinstance(loaded, dict):
        return loaded

    start = stripped.find("{")
    end = stripped.rfind("}")
    if start < 0 or end < 0 or end <= start:
        raise ValueError("Could not locate JSON object in model response")

    candidate = stripped[start : end + 1]
    parsed = json.loads(candidate)
    if not isinstance(parsed, dict):
        raise ValueError("Model response JSON must be an object")
    return parsed


def parse_model_from_text(text: str, model_class: type[ModelT]) -> ModelT:
    payload = _extract_json_object(text)
    try:
        return model_class.model_validate(payload)
    except ValidationError as exc:
        raise ValueError(str(exc)) from exc


def compute_grounding_contract(state: GraphState) -> dict[str, Any]:
    """Compute a uniform grounding contract for REST, SSE, MCP, and A2A consumers."""
    from app.pipeline.state import RetrievalMode

    abstained = bool(state.abstained)
    unverified_retry_cap = "hallucination_grader:retry_cap_reached" in state.edge_transitions
    retrieval_mode = state.retrieval_mode or RetrievalMode.PARAMETRIC

    if abstained or state.verification_mode == "fast":
        grounded = False
    elif state.grounded is not None:
        grounded = bool(state.grounded)
    else:
        grounded = retrieval_mode == RetrievalMode.GROUNDED and not unverified_retry_cap

    # Calibrate confidence in [0.0, 1.0] from citation/relevance scores and verification outcome.
    candidate_scores: list[float] = []
    for citation in state.citations:
        if citation.score is not None:
            candidate_scores.append(max(0.0, min(1.0, float(citation.score))))
    if not candidate_scores:
        for doc in state.relevant_documents:
            raw_score = state.relevance_scores.get(doc.chunk_id, doc.score)
            candidate_scores.append(max(0.0, min(1.0, float(raw_score))))

    top_scores = sorted(candidate_scores, reverse=True)[:3]
    evidence_score = sum(top_scores) / len(top_scores) if top_scores else 0.5

    if abstained:
        confidence = 0.0
    elif retrieval_mode == RetrievalMode.PARAMETRIC:
        confidence = 0.35
    elif state.verification_mode == "fast":
        confidence = round(min(0.80, max(0.45, 0.35 + (0.45 * evidence_score))), 4)
    elif unverified_retry_cap or not grounded:
        confidence = round(min(0.35, max(0.1, evidence_score * 0.4)), 4)
    else:
        confidence = round(min(1.0, max(0.55, 0.45 + (0.55 * evidence_score))), 4)

    return {
        "grounded": grounded,
        "abstained": abstained,
        "verification_mode": state.verification_mode,
        "confidence": confidence,
        "citations": [item.model_dump(mode="json") for item in state.citations],
    }
