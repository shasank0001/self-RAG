from __future__ import annotations

import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import Settings, get_settings
from app.core.pipeline_config import load_pipeline_config
from app.pipeline.evals.benchmark import (
    DEFAULT_BENCHMARK_CONFIGS,
    BenchmarkConfigName,
    RerankerProviderLiteral,
    build_benchmark_embedding_router,
    load_benchmark_dataset,
    run_benchmark,
)
from app.router.llm_router import LLMRouter


def _build_override_router(
    *,
    base_settings: Settings,
    provider: str | None,
    model: str | None,
) -> tuple[LLMRouter, str, str]:
    updates: dict[str, object] = {}
    if provider:
        updates["llm_provider"] = provider
    if model:
        updates["llm_model"] = model
    resolved_settings = base_settings.model_copy(update=updates) if updates else base_settings
    cfg = load_pipeline_config(resolved_settings)
    router = LLMRouter(settings=resolved_settings, pipeline_config=cfg)
    primary = cfg.llm.nodes["answer_generator"]
    return router, primary.provider, primary.model


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the zero-oracle Self-RAG Atlas public benchmark harness."
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "data" / "benchmarks",
        help="Path to a .jsonl/.json benchmark file or directory of .jsonl slice files.",
    )
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="Run against the committed 12-case schema-validation smoke fixture.",
    )
    parser.add_argument(
        "--configs",
        nargs="+",
        choices=list(DEFAULT_BENCHMARK_CONFIGS),
        default=list(DEFAULT_BENCHMARK_CONFIGS),
        help="Pipeline configurations to compare side-by-side.",
    )
    parser.add_argument(
        "--contextual",
        action="store_true",
        help="Enable opt-in contextual chunk prefixing during corpus indexing.",
    )
    parser.add_argument(
        "--reranker",
        default="lexical",
        choices=["onnx", "cohere", "jina", "lexical", "none"],
        help="Reranker provider for Self-RAG v2 configs (default: lexical).",
    )
    parser.add_argument("--provider", default=None, help="Override LLM provider (e.g. openai, anthropic, gemini, ollama).")
    parser.add_argument("--model", default=None, help="Override LLM model ID.")
    parser.add_argument("--embedding-provider", default=None, help="Override embedding provider.")
    parser.add_argument("--embedding-model", default=None, help="Override embedding model.")
    parser.add_argument("--embedding-dimensions", type=int, default=None, help="Override embedding dimensions.")
    parser.add_argument(
        "--judge-provider",
        default=None,
        help="Independent LLM-as-judge provider (defaults to --provider if omitted).",
    )
    parser.add_argument(
        "--judge-model",
        default=None,
        help="Independent LLM-as-judge model ID (defaults to --model if omitted).",
    )
    parser.add_argument(
        "--no-judge",
        action="store_true",
        help="Disable LLM-as-judge faithfulness scoring (deterministic retrieval + gold-doc citation overlap only).",
    )
    parser.add_argument("--output-json", type=Path, default=None, help="Optional path to write full JSON report.")
    parser.add_argument("--output-md", type=Path, default=None, help="Optional path to write Markdown summary table.")
    args = parser.parse_args(argv)

    backend_root = Path(__file__).resolve().parents[1]
    dataset_path = (
        backend_root / "tests" / "evals" / "benchmark_smoke_fixture.json"
        if args.smoke
        else args.dataset
    )
    dataset = load_benchmark_dataset(dataset_path)

    settings = get_settings()
    router, llm_provider, llm_model = _build_override_router(
        base_settings=settings,
        provider=args.provider,
        model=args.model,
    )

    cfg_default = load_pipeline_config(settings)
    embed_provider = args.embedding_provider or settings.embedding_provider or cfg_default.embedding.active_provider
    embed_model = args.embedding_model or settings.embedding_model or cfg_default.embedding.active_model
    embed_dims = args.embedding_dimensions or settings.embedding_dimensions or cfg_default.embedding.dimensions
    embedding_router = build_benchmark_embedding_router(
        settings=settings,
        provider_name=embed_provider,
        model_name=embed_model,
        dimensions=embed_dims,
    )

    judge_router: LLMRouter | None = None
    judge_provider_label: str | None = None
    judge_model_label: str | None = None
    if not args.no_judge:
        judge_router, judge_provider_label, judge_model_label = _build_override_router(
            base_settings=settings,
            provider=args.judge_provider or args.provider,
            model=args.judge_model or args.model,
        )

    configs_tuple: tuple[BenchmarkConfigName, ...] = tuple(args.configs)  # type: ignore[assignment]
    reranker_choice: RerankerProviderLiteral = args.reranker  # type: ignore[assignment]
    report = run_benchmark(
        dataset=dataset,
        configs=configs_tuple,
        router=router,
        embedding_router=embedding_router,
        judge_router=judge_router,
        contextual=bool(args.contextual),
        reranker_provider=reranker_choice,
        llm_provider_label=llm_provider,
        llm_model_label=llm_model,
        embedding_provider_label=embed_provider,
        embedding_model_label=embed_model,
        embedding_dimensions=embed_dims,
        judge_provider_label=judge_provider_label,
        judge_model_label=judge_model_label,
        settings=settings,
    )

    markdown = report.to_markdown()
    print(markdown)

    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(report.to_json(), encoding="utf-8")
    if args.output_md is not None:
        args.output_md.parent.mkdir(parents=True, exist_ok=True)
        args.output_md.write_text(markdown + "\n", encoding="utf-8")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
