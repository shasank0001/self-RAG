from __future__ import annotations

from pathlib import Path

from app.pipeline.evals.ablation import run_ablation_evaluation


def test_ablation_suite_shows_hybrid_rerank_and_self_rag_gains() -> None:
    dataset_path = Path(__file__).resolve().parent / "evals" / "ablation_eval_dataset.json"
    report = run_ablation_evaluation(dataset_path)

    by_mode = {item.mode: item for item in report.summaries}
    assert set(by_mode.keys()) == {"dense_only", "hybrid_rrf", "hybrid_rerank", "full_self_rag"}

    # Hybrid + Reranker outperforms dense-only on identifier/keyword queries.
    assert by_mode["hybrid_rerank"].top1_precision > by_mode["dense_only"].top1_precision
    assert by_mode["hybrid_rerank"].citation_precision > by_mode["dense_only"].citation_precision

    # Full Self-RAG filters irrelevant out-of-corpus retrievals for clean abstention.
    assert by_mode["full_self_rag"].abstention_accuracy > by_mode["dense_only"].abstention_accuracy
    assert by_mode["full_self_rag"].citation_precision == 1.0
    assert by_mode["full_self_rag"].abstention_accuracy == 1.0

    markdown = report.to_markdown()
    assert "| Mode | Top-1 Precision |" in markdown
    assert "`full_self_rag`" in markdown
