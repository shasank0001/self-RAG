from __future__ import annotations

import asyncio
import statistics
import time
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

from app.core.config import Settings
from app.core.pipeline_config import SelfRagConfig
from app.pipeline.state import ProviderMessage, ProviderRequest, ProviderResponse
from app.router.llm_router import LLMRouter, ProviderAdapter, RouterCallError
from app.router.error_types import RouterErrorType

REPO_ROOT = Path(__file__).resolve().parents[2]


def _phase6_config() -> SelfRagConfig:
    return SelfRagConfig.model_validate(
        {
            "llm": {
                "fallback_chain": ["primary", "secondary", "tertiary"],
                "fallback_models": {
                    "primary": "m-primary",
                    "secondary": "m-secondary",
                    "tertiary": "m-tertiary",
                },
                "nodes": {
                    "retrieval_decision": {"provider": "primary", "model": "m-primary"},
                    "relevance_grader": {"provider": "primary", "model": "m-primary"},
                    "query_rewriter": {"provider": "primary", "model": "m-primary"},
                    "answer_generator": {"provider": "primary", "model": "m-primary"},
                    "hallucination_grader": {"provider": "primary", "model": "m-primary"},
                },
                "timeouts_ms": {"default": 1500, "generation": 1500},
                "retries": {"transient_max": 0},
            }
        }
    )


@dataclass
class SleepyAdapter(ProviderAdapter):
    delay_ms: float
    fail: bool

    async def generate(self, request: ProviderRequest) -> ProviderResponse:
        await asyncio.sleep(self.delay_ms / 1000)
        if self.fail:
            raise RouterCallError(
                error_type=RouterErrorType.TIMEOUT,
                message=f"{request.provider} timeout",
                retryable=True,
            )
        return ProviderResponse(
            provider=request.provider,
            model=request.model,
            content='{"decision":"retrieve","reason":"ok"}',
            raw_payload={"ok": True},
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        )


@pytest.mark.asyncio
async def test_fallback_continuity_and_latency_budget_under_primary_degradation() -> None:
    router = LLMRouter(
        settings=Settings(),
        pipeline_config=_phase6_config(),
        adapters={
            "primary": SleepyAdapter(delay_ms=60, fail=True),
            "secondary": SleepyAdapter(delay_ms=40, fail=False),
            "tertiary": SleepyAdapter(delay_ms=10, fail=False),
        },
    )
    baseline_router = LLMRouter(
        settings=Settings(),
        pipeline_config=_phase6_config(),
        adapters={
            "primary": SleepyAdapter(delay_ms=40, fail=False),
            "secondary": SleepyAdapter(delay_ms=40, fail=False),
            "tertiary": SleepyAdapter(delay_ms=10, fail=False),
        },
    )

    async def _run_once(r: LLMRouter) -> float:
        started = time.perf_counter()
        result = await r.call_node(
            node_name="retrieval_decision",
            messages=[ProviderMessage(role="user", content="policy query")],
        )
        assert result.content
        return (time.perf_counter() - started) * 1000

    degraded_latencies = [await _run_once(router) for _ in range(30)]
    baseline_latencies = [await _run_once(baseline_router) for _ in range(30)]

    degraded_p95 = statistics.quantiles(degraded_latencies, n=20, method="inclusive")[18]
    baseline_p95 = statistics.quantiles(baseline_latencies, n=20, method="inclusive")[18]
    inflation_ratio = degraded_p95 / max(baseline_p95, 1.0)

    assert inflation_ratio <= 3.0
    assert all(latency < 1500 for latency in degraded_latencies)


def test_alert_rules_thresholds_and_real_ingestion_prometheus_metrics() -> None:
    import re

    from app.observability.metrics import get_metrics_registry
    from app.services.ingestion.metrics import IngestionMetricsRegistry

    with open(REPO_ROOT / "ops/monitoring/prometheus/alerts_phase6.yml", encoding="utf-8") as f:
        payload = yaml.safe_load(f)

    rules = {rule["alert"]: rule for rule in payload["groups"][0]["rules"]}
    assert {
        "SelfRagHighChatLatencyP95",
        "SelfRagProviderFallbackSpike",
        "SelfRagIngestionFailuresHigh",
        "SelfRagCostDriftDetected",
    }.issubset(rules.keys())

    # Verify latency alert compares millisecond histogram against millisecond threshold (2500ms, not 2.5).
    latency_expr = str(rules["SelfRagHighChatLatencyP95"]["expr"])
    assert "selfrag_provider_call_latency_ms_bucket" in latency_expr
    latency_match = re.search(r">\s*([0-9]+(?:\.[0-9]+)?)\s*$", latency_expr)
    assert latency_match is not None
    assert float(latency_match.group(1)) == 2500.0

    assert "selfrag_provider_fallback_total" in str(rules["SelfRagProviderFallbackSpike"]["expr"])
    assert 'selfrag_ingestion_jobs_total{status="failed"}' in str(rules["SelfRagIngestionFailuresHigh"]["expr"])
    assert "selfrag_usage_cost_drift_events_total" in str(rules["SelfRagCostDriftDetected"]["expr"])

    # Verify real Prometheus emission and bounded stage duration history.
    ingestion_metrics = IngestionMetricsRegistry()
    ingestion_metrics.incr("failed")
    ingestion_metrics.incr("succeeded")
    for idx in range(1200):
        ingestion_metrics.observe_stage("parse", float(idx))

    assert len(ingestion_metrics.stage_durations_ms["parse"]) == 1000
    prom_text = get_metrics_registry().render_prometheus()
    assert 'selfrag_ingestion_jobs_total{status="failed"}' in prom_text
    assert 'selfrag_ingestion_jobs_total{status="succeeded"}' in prom_text
    assert 'selfrag_ingestion_stage_duration_ms_bucket{le=' in prom_text


def test_stream_cursor_monotonicity_under_replay() -> None:
    from app.api.v1.routes.chat import StreamEvent, _sequence_events

    assistant_message_id = "11111111-1111-1111-1111-111111111111"
    events = [
        StreamEvent(id="", event="token", data={"text": "a"}, ts="2026-01-01T00:00:00Z"),
        StreamEvent(id="", event="token", data={"text": "b"}, ts="2026-01-01T00:00:01Z"),
        StreamEvent(id="", event="done", data={"ok": True}, ts="2026-01-01T00:00:02Z"),
    ]
    from uuid import UUID

    assigned = _sequence_events(assistant_message_id=UUID(assistant_message_id), events=events)
    ids = [event.id for event in assigned]
    assert ids == [
        f"{assistant_message_id}:1",
        f"{assistant_message_id}:2",
        f"{assistant_message_id}:3",
    ]
    done_count = sum(1 for event in assigned if event.event == "done")
    assert done_count == 1
