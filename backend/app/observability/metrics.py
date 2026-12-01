from __future__ import annotations

import threading
from datetime import UTC, date, datetime

from fastapi import APIRouter
from fastapi.responses import PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest
from pydantic import BaseModel, ConfigDict

DEFAULT_LATENCY_BUCKETS = (10.0, 25.0, 50.0, 100.0, 250.0, 500.0, 1000.0, 2500.0, 5000.0, 10000.0)


def _label_value(value: object) -> str:
    if value in {None, ""}:
        return "unknown"
    return str(value)


def _normalize_counter_name(name: str) -> str:
    # prometheus_client appends `_total` to counter samples automatically.
    return name[:-6] if name.endswith("_total") else name


class UsageRollupRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str
    model: str
    day: date
    requests: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    provider_reported_cost_usd: float = 0.0
    estimated_cost_usd: float = 0.0
    fallback_rate: float = 0.0
    fallback_events: int = 0


class MetricsRegistry:
    """Thread-safe Prometheus metrics registry backed by prometheus_client (bounded O(buckets) memory)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._registry = CollectorRegistry(auto_describe=True)
        self._counters: dict[str, tuple[Counter, tuple[str, ...]]] = {}
        self._histograms: dict[str, tuple[Histogram, tuple[str, ...]]] = {}

    def inc(self, name: str, value: float = 1.0, **labels: object) -> None:
        if value < 0:
            return
        with self._lock:
            metric_key = _normalize_counter_name(name)
            entry = self._counters.get(metric_key)
            if entry is None:
                label_names = tuple(sorted(labels.keys()))
                counter = Counter(
                    metric_key,
                    f"Counter for {metric_key}",
                    labelnames=label_names,
                    registry=self._registry,
                )
                entry = (counter, label_names)
                self._counters[metric_key] = entry
            counter, label_names = entry
            if label_names:
                resolved = {label: _label_value(labels.get(label)) for label in label_names}
                counter.labels(**resolved).inc(value)
            else:
                counter.inc(value)

    def observe(self, name: str, value: float, **labels: object) -> None:
        with self._lock:
            entry = self._histograms.get(name)
            if entry is None:
                label_names = tuple(sorted(labels.keys()))
                histogram = Histogram(
                    name,
                    f"Histogram for {name}",
                    labelnames=label_names,
                    buckets=DEFAULT_LATENCY_BUCKETS,
                    registry=self._registry,
                )
                entry = (histogram, label_names)
                self._histograms[name] = entry
            histogram, label_names = entry
            if label_names:
                resolved = {label: _label_value(labels.get(label)) for label in label_names}
                histogram.labels(**resolved).observe(value)
            else:
                histogram.observe(value)

    def render_prometheus(self) -> str:
        with self._lock:
            return generate_latest(self._registry).decode("utf-8")


_METRICS = MetricsRegistry()


def get_metrics_registry() -> MetricsRegistry:
    return _METRICS


def get_metrics_router() -> APIRouter:
    router = APIRouter(tags=["metrics"])

    @router.get("/metrics", response_class=PlainTextResponse, include_in_schema=False)
    async def metrics_endpoint() -> PlainTextResponse:
        payload = get_metrics_registry().render_prometheus()
        return PlainTextResponse(content=payload, media_type=CONTENT_TYPE_LATEST)

    return router


def record_usage_rollup(
    *,
    provider: str,
    model: str,
    tokens_in: int,
    tokens_out: int,
    provider_reported_cost_usd: float,
    estimated_cost_usd: float,
    fallback: bool,
) -> UsageRollupRecord:
    now = datetime.now(UTC)
    day = date(year=now.year, month=now.month, day=now.day)

    requests = 1
    fallback_events = 1 if fallback else 0
    fallback_rate = 1.0 if fallback else 0.0
    return UsageRollupRecord(
        provider=provider,
        model=model,
        day=day,
        requests=requests,
        tokens_in=max(tokens_in, 0),
        tokens_out=max(tokens_out, 0),
        provider_reported_cost_usd=max(provider_reported_cost_usd, 0.0),
        estimated_cost_usd=max(estimated_cost_usd, 0.0),
        fallback_events=fallback_events,
        fallback_rate=fallback_rate,
    )
