from __future__ import annotations

from typing import Any
from uuid import uuid4

import httpx
import pytest

from app.core.config import Settings
from app.core.pipeline_config import SelfRagConfig, load_pipeline_config
from app.pipeline.state import RetrievedDocument
from app.services.ingestion import embeddings as emb_mod
from app.services.ingestion.embeddings import (
    DeterministicEmbeddingProvider,
    DeterministicTestEmbeddingProvider,
    FastEmbedEmbeddingProvider,
    build_embedding_provider_from_values,
)
from app.services.ingestion.errors import ExternalDependencyError
from app.services.retrieval import reranker as reranker_mod
from app.services.retrieval.reranker import (
    CohereReranker,
    JinaReranker,
    LexicalCrossReranker,
    LocalOnnxReranker,
    NoOpReranker,
    build_reranker,
    normalize_rerank_score,
)


def _doc(chunk_id: str, text: str, score: float = 0.5) -> RetrievedDocument:
    return RetrievedDocument(
        chunk_id=chunk_id,
        chunk_text=text,
        item_name=f"{chunk_id}.md",
        bin_id=uuid4(),
        bin_title="Docs",
        score=score,
    )


def test_normalize_rerank_score_calibrates_probabilities_and_logits() -> None:
    assert normalize_rerank_score(0.85) == 0.85
    assert normalize_rerank_score(0.0) == 0.0
    assert normalize_rerank_score(1.0) == 1.0
    # Unbounded logits map cleanly onto (0, 1) via sigmoid.
    assert 0.5 < normalize_rerank_score(2.0, from_logits=True) < 1.0
    assert 0.0 < normalize_rerank_score(-2.0, from_logits=True) < 0.5
    assert normalize_rerank_score(0.0, from_logits=True) == 0.5
    assert 0.5 < normalize_rerank_score(4.5) < 1.0
    assert 0.0 < normalize_rerank_score(-3.0) < 0.5


def test_reranker_factory_and_env_overrides() -> None:
    cfg = load_pipeline_config(Settings(RERANKER_PROVIDER="jina", JINA_API_KEY="jina-key"))
    assert cfg.pipeline.retrieval.reranker_provider == "jina"
    assert cfg.pipeline.retrieval.reranker_model == "jina-reranker-v2-base-multilingual"
    assert isinstance(build_reranker(cfg, Settings(JINA_API_KEY="jina-key")), JinaReranker)

    onnx_cfg = load_pipeline_config(Settings(RERANKER_PROVIDER="onnx"))
    assert onnx_cfg.pipeline.retrieval.reranker_provider == "onnx"
    assert onnx_cfg.pipeline.retrieval.reranker_model == "ms-marco-MiniLM-L-12-v2"
    assert isinstance(build_reranker(onnx_cfg), LocalOnnxReranker)

    cohere_cfg = load_pipeline_config(Settings(RERANKER_PROVIDER="cohere"))
    assert isinstance(build_reranker(cohere_cfg, Settings(COHERE_API_KEY="ck")), CohereReranker)

    none_cfg = load_pipeline_config(Settings(RERANKER_PROVIDER="none"))
    assert isinstance(build_reranker(none_cfg), NoOpReranker)

    default_cfg = SelfRagConfig()
    assert isinstance(build_reranker(default_cfg), LocalOnnxReranker)

    lexical_cfg = load_pipeline_config(Settings(RERANKER_PROVIDER="lexical"))
    assert isinstance(build_reranker(lexical_cfg), LexicalCrossReranker)


@pytest.mark.asyncio
async def test_jina_reranker_calls_api_and_calibrates_scores(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []

    class _FakeJinaClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeJinaClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any]) -> httpx.Response:
            captured.append({"url": url, "headers": headers, "json": json})
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"index": 1, "relevance_score": 0.94},
                        {"index": 0, "relevance_score": 0.21},
                    ]
                },
            )

    monkeypatch.setattr(httpx, "AsyncClient", _FakeJinaClient)
    docs = [_doc("d0", "Unrelated gardening tips"), _doc("d1", "Postgres pgvector HNSW indexing")]
    reranker = JinaReranker(api_key="jina-secret", model="jina-reranker-v2-base-multilingual")
    result = await reranker.rerank(query="pgvector HNSW", documents=docs, top_n=2)

    assert [d.chunk_id for d in result] == ["d1", "d0"]
    assert result[0].score == 0.94
    assert result[1].score == 0.21
    assert captured[0]["url"] == "https://api.jina.ai/v1/rerank"
    assert captured[0]["headers"]["Authorization"] == "Bearer jina-secret"


@pytest.mark.asyncio
async def test_local_onnx_reranker_supports_flashrank_fastembed_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docs = [_doc("d0", "First passage"), _doc("d1", "Best matching passage")]

    # 1. Mocked FlashRank backend
    class _FakeRanker:
        def rerank(self, req: Any) -> list[dict[str, Any]]:
            return [{"id": 1, "score": 0.91}, {"id": 0, "score": 0.12}]

    class _FakeReq:
        def __init__(self, *, query: str, passages: list[dict[str, Any]]) -> None:
            self.query = query
            self.passages = passages

    monkeypatch.setattr(
        reranker_mod,
        "_load_onnx_reranker_backend",
        lambda _model, preferred="onnx": ("flashrank", (_FakeRanker(), _FakeReq)),
    )
    fr_out = await LocalOnnxReranker(model="ms-marco-MiniLM-L-12-v2").rerank(
        query="best matching", documents=docs, top_n=2
    )
    assert [d.chunk_id for d in fr_out] == ["d1", "d0"]
    assert 0.9 <= fr_out[0].score <= 1.0

    # 2. Mocked FastEmbed cross-encoder backend returning raw logits
    class _FakeCrossEncoder:
        def rerank(self, query: str, texts: list[str]) -> list[float]:
            return [-2.5, 3.0]

    monkeypatch.setattr(
        reranker_mod,
        "_load_onnx_reranker_backend",
        lambda _model, preferred="onnx": ("fastembed", _FakeCrossEncoder()),
    )
    fe_out = await LocalOnnxReranker(model="BAAI/bge-reranker-base").rerank(
        query="best matching", documents=docs, top_n=2
    )
    assert [d.chunk_id for d in fe_out] == ["d1", "d0"]
    assert 0.9 < fe_out[0].score < 1.0
    assert 0.0 < fe_out[1].score < 0.2

    # 3. Missing optional extra gracefully falls back to LexicalCrossReranker
    monkeypatch.setattr(reranker_mod, "_load_onnx_reranker_backend", lambda _model, preferred="onnx": None)
    fb_out = await LocalOnnxReranker().rerank(query="best matching passage", documents=docs, top_n=2)
    assert [d.chunk_id for d in fb_out] == ["d1", "d0"]
    assert all(0.0 <= d.score <= 1.0 for d in fb_out)


@pytest.mark.asyncio
async def test_fastembed_provider_and_deterministic_test_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    # DeterministicTestEmbeddingProvider is canonical; old class name remains an alias.
    assert DeterministicEmbeddingProvider is DeterministicTestEmbeddingProvider

    det = build_embedding_provider_from_values(
        provider_name="deterministic_test",
        model_name="deterministic-v1",
        dimensions=8,
        settings=Settings(),
    )
    assert isinstance(det, DeterministicTestEmbeddingProvider)
    assert len((await det.embed(["hello"]))[0]) == 8

    # 'local' without fastembed fails fast in non-test environments.
    monkeypatch.setattr(emb_mod, "_is_fastembed_available", lambda: False)
    with pytest.raises(ExternalDependencyError, match="fastembed"):
        build_embedding_provider_from_values(
            provider_name="local",
            model_name="BAAI/bge-base-en-v1.5",
            dimensions=768,
            settings=Settings(APP_ENV="development"),
        )

    # 'local' in APP_ENV=test emits DeprecationWarning and returns DeterministicTestEmbeddingProvider.
    with pytest.warns(DeprecationWarning, match="deterministic_test"):
        test_local = build_embedding_provider_from_values(
            provider_name="local",
            model_name="det",
            dimensions=8,
            settings=Settings(APP_ENV="test"),
        )
    assert isinstance(test_local, DeterministicTestEmbeddingProvider)

    # 'fastembed' builds FastEmbedEmbeddingProvider and runs mocked TextEmbedding.
    class _FakeTextEmbedding:
        def embed(self, texts: list[str]) -> list[list[float]]:
            return [[0.25, 0.5, 0.75, 1.0] for _ in texts]

    monkeypatch.setattr(emb_mod, "_load_fastembed_model", lambda _model: _FakeTextEmbedding())
    provider = build_embedding_provider_from_values(
        provider_name="fastembed",
        model_name="BAAI/bge-small-en-v1.5",
        dimensions=4,
        settings=Settings(),
    )
    assert isinstance(provider, FastEmbedEmbeddingProvider)
    vecs = await provider.embed(["hello world", "second chunk"])
    assert vecs == [[0.25, 0.5, 0.75, 1.0], [0.25, 0.5, 0.75, 1.0]]


def test_fastembed_reranker_maps_flashrank_short_model_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib
    from types import SimpleNamespace

    from app.services.retrieval import reranker as reranker_mod

    reranker_mod._ONNX_MODEL_CACHE.clear()
    captured_models: list[str] = []

    class _FakeFastEmbedCE:
        def __init__(self, model_name: str) -> None:
            captured_models.append(model_name)

        def rerank(self, query: str, documents: list[str]) -> list[float]:
            return [0.9 for _ in documents]

    real_import = importlib.import_module

    def fake_import(name: str, package: str | None = None) -> Any:
        if name == "flashrank":
            raise ImportError("no flashrank")
        if name == "fastembed.rerank.cross_encoder":
            return SimpleNamespace(TextCrossEncoder=_FakeFastEmbedCE)
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", fake_import)
    loaded = reranker_mod._load_onnx_reranker_backend("ms-marco-MiniLM-L-12-v2", preferred="onnx")
    assert loaded is not None
    assert loaded[0] == "fastembed"
    assert captured_models == ["Xenova/ms-marco-MiniLM-L-12-v2"]
    reranker_mod._ONNX_MODEL_CACHE.clear()


def test_config_yaml_defaults_to_onnx_reranker() -> None:
    cfg = load_pipeline_config(Settings(RERANKER_PROVIDER="", RERANKER_MODEL=""))
    assert cfg.pipeline.retrieval.reranker_provider == "onnx"
    assert cfg.pipeline.retrieval.reranker_model == "ms-marco-MiniLM-L-12-v2"
