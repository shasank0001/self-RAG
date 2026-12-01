from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.pipeline.evals.ablation import run_ablation_evaluation
from app.pipeline.evals.harness import build_offline_graph_result, run_phase4_evaluation


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Self-RAG golden evaluation or 4-mode ablation suite.")
    parser.add_argument(
        "--ablation",
        action="store_true",
        help="Run the 4-mode retrieval ablation benchmark (dense_only -> hybrid_rrf -> hybrid_rerank -> full_self_rag).",
    )
    args = parser.parse_args(argv)

    backend_root = Path(__file__).resolve().parents[1]
    if args.ablation:
        dataset_path = backend_root / "tests" / "evals" / "ablation_eval_dataset.json"
        report = run_ablation_evaluation(dataset_path)
        print(report.to_markdown())
        return 0

    dataset_path = backend_root / "tests" / "evals" / "golden_phase4_eval_dataset.json"
    output_path = backend_root / "tests" / "evals" / "phase4_eval_report.json"

    report = run_phase4_evaluation(dataset_path, runner=build_offline_graph_result)
    output_path.write_text(report.to_json(), encoding="utf-8")

    if report.totals["failed"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
