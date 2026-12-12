from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.pipeline.evals.benchmark import BenchmarkCase, BenchmarkCorpusDoc

HF_ROWS_URL = "https://datasets-server.huggingface.co/rows"

# Pinned public dataset coordinates on HuggingFace Datasets Server.
DATASET_SPECS: dict[str, list[dict[str, str]]] = {
    "ragbench": [
        {"dataset": "rungalileo/ragbench", "config": "techqa", "split": "test"},
        {"dataset": "rungalileo/ragbench", "config": "delucionqa", "split": "test"},
    ],
    "rgb": [
        # Public RGB negative-rejection / noisy-distractor evaluation slices
        {"dataset": "AtlaAI/rgb-en-refine", "config": "default", "split": "test"},
        {"dataset": "rungalileo/ragbench", "config": "hotpotqa", "split": "test"},
    ],
    "multihop": [
        {"dataset": "yixuantt/MultiHopRAG", "config": "MultiHopRAG", "split": "train"},
        {"dataset": "allenai/qasper", "config": "qasper", "split": "validation"},
    ],
}


def _fetch_hf_rows(
    client: httpx.Client,
    *,
    dataset: str,
    config: str,
    split: str,
    offset: int,
    length: int,
) -> list[dict[str, Any]]:
    response = client.get(
        HF_ROWS_URL,
        params={
            "dataset": dataset,
            "config": config,
            "split": split,
            "offset": offset,
            "length": length,
        },
        timeout=30.0,
    )
    response.raise_for_status()
    payload = response.json()
    rows = payload.get("rows")
    if not isinstance(rows, list):
        return []
    return [item["row"] for item in rows if isinstance(item, dict) and isinstance(item.get("row"), dict)]


def _normalize_ragbench_row(row: dict[str, Any], *, idx: int, source_tag: str) -> BenchmarkCase | None:
    query = str(row.get("question") or "").strip()
    documents = row.get("documents")
    if not query or not isinstance(documents, list) or not documents:
        return None
    corpus: list[BenchmarkCorpusDoc] = []
    relevant_ids: list[str] = []
    for doc_idx, raw_doc in enumerate(documents):
        text = str(raw_doc).strip()
        if not text:
            continue
        doc_id = f"ragbench-{source_tag}-{idx}-doc-{doc_idx}"
        corpus.append(
            BenchmarkCorpusDoc(
                doc_id=doc_id,
                title=f"RAGBench {source_tag} Doc {doc_idx + 1}",
                text=text,
                source_type="benchmark",
            )
        )
        # RAGBench includes supporting docs in `documents`; mark non-empty ones when relevance annotations absent.
        relevant_ids.append(doc_id)

    if not corpus:
        return None

    # Use explicit supported document indices if present in RAGBench row
    supported_indices = row.get("all_relevant_sentence_keys") or row.get("documents_sentences")
    if isinstance(row.get("adherence_score"), (int, float)) and row["adherence_score"] == 0:
        pass
    if isinstance(supported_indices, list) and supported_indices and all(isinstance(k, str) for k in supported_indices):
        matched_doc_indices: set[int] = set()
        for key in supported_indices:
            prefix = key.split("_", 1)[0]
            if prefix.isdigit():
                matched_doc_indices.add(int(prefix))
        if matched_doc_indices:
            relevant_ids = [
                f"ragbench-{source_tag}-{idx}-doc-{doc_i}"
                for doc_i in sorted(matched_doc_indices)
                if 0 <= doc_i < len(corpus)
            ] or relevant_ids[:1]

    reference = str(row.get("response") or row.get("answer") or "").strip() or None
    return BenchmarkCase(
        case_id=f"ragbench-{source_tag}-{row.get('id', idx)}",
        slice="ragbench",
        query=query,
        relevant_doc_ids=relevant_ids,
        answerable=True,
        reference_answer=reference,
        corpus=corpus,
        metadata={"source": f"rungalileo/ragbench:{source_tag}"},
    )


def _normalize_rgb_row(row: dict[str, Any], *, idx: int, source_tag: str) -> BenchmarkCase | None:
    query = str(row.get("query") or row.get("question") or "").strip()
    if not query:
        return None
    negatives = row.get("negative") or row.get("negative_docs") or row.get("documents") or []
    if isinstance(negatives, str):
        negatives = [negatives]
    if not isinstance(negatives, list) or not negatives:
        return None

    corpus: list[BenchmarkCorpusDoc] = []
    for doc_idx, raw_doc in enumerate(negatives[:5]):
        text = str(raw_doc).strip()
        if not text:
            continue
        corpus.append(
            BenchmarkCorpusDoc(
                doc_id=f"rgb-{source_tag}-{idx}-distractor-{doc_idx}",
                title=f"Distractor Passage {doc_idx + 1}",
                text=text,
                source_type="benchmark",
            )
        )
    if not corpus:
        return None

    return BenchmarkCase(
        case_id=f"rgb-{source_tag}-{row.get('id', idx)}",
        slice="rgb",
        query=query,
        relevant_doc_ids=[],
        answerable=False,
        reference_answer=None,
        corpus=corpus,
        metadata={"source": source_tag, "task": "negative_rejection"},
    )


def _normalize_multihop_row(row: dict[str, Any], *, idx: int, source_tag: str) -> BenchmarkCase | None:
    query = str(row.get("query") or row.get("question") or "").strip()
    if not query:
        return None

    corpus: list[BenchmarkCorpusDoc] = []
    relevant_ids: list[str] = []

    evidence_list = row.get("evidence_list")
    if isinstance(evidence_list, list) and evidence_list:
        for ev_idx, ev in enumerate(evidence_list):
            if not isinstance(ev, dict):
                continue
            fact = str(ev.get("fact") or ev.get("text") or "").strip()
            title = str(ev.get("title") or f"Evidence {ev_idx + 1}").strip()
            if not fact:
                continue
            doc_id = f"multihop-{source_tag}-{idx}-ev-{ev_idx}"
            corpus.append(
                BenchmarkCorpusDoc(
                    doc_id=doc_id,
                    title=title,
                    text=fact,
                    source_type="benchmark",
                )
            )
            relevant_ids.append(doc_id)
    elif isinstance(row.get("full_text"), dict):
        # QASPER paper sections
        sections = row["full_text"].get("section_name") or []
        paragraphs = row["full_text"].get("paragraphs") or []
        for sec_idx, (sec_name, paras) in enumerate(zip(sections, paragraphs, strict=False)):
            joined = "\n".join(str(p) for p in paras if p) if isinstance(paras, list) else str(paras)
            if not joined.strip():
                continue
            doc_id = f"multihop-{source_tag}-{idx}-sec-{sec_idx}"
            corpus.append(
                BenchmarkCorpusDoc(
                    doc_id=doc_id,
                    title=str(row.get("title") or f"Paper {idx}"),
                    section_heading=str(sec_name or f"Section {sec_idx + 1}"),
                    text=joined.strip(),
                    source_type="benchmark",
                )
            )
        if corpus:
            relevant_ids = [doc.doc_id for doc in corpus[:2]]

    if not corpus:
        return None

    answer = row.get("answer")
    reference = str(answer).strip() if answer is not None else None
    return BenchmarkCase(
        case_id=f"multihop-{source_tag}-{row.get('id', idx)}",
        slice="multihop",
        query=query,
        relevant_doc_ids=relevant_ids,
        answerable=True,
        reference_answer=reference,
        corpus=corpus,
        metadata={"source": source_tag},
    )


def download_slice(
    client: httpx.Client,
    *,
    slice_name: str,
    limit: int,
) -> list[BenchmarkCase]:
    specs = DATASET_SPECS[slice_name]
    cases: list[BenchmarkCase] = []
    normalizer = {
        "ragbench": _normalize_ragbench_row,
        "rgb": _normalize_rgb_row,
        "multihop": _normalize_multihop_row,
    }[slice_name]

    for spec in specs:
        if len(cases) >= limit:
            break
        remaining = limit - len(cases)
        try:
            rows = _fetch_hf_rows(
                client,
                dataset=spec["dataset"],
                config=spec["config"],
                split=spec["split"],
                offset=0,
                length=min(remaining * 2, 100),
            )
        except Exception as exc:  # noqa: BLE001
            print(
                f"[warn] Could not fetch {spec['dataset']} ({spec['config']}/{spec['split']}): {exc}",
                file=sys.stderr,
            )
            continue

        source_tag = f"{spec['dataset'].split('/')[-1]}_{spec['config']}"
        for idx, row in enumerate(rows):
            if len(cases) >= limit:
                break
            normalized = normalizer(row, idx=idx, source_tag=source_tag)
            if normalized is not None:
                cases.append(normalized)

    return cases


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Download pinned public RAG benchmark slices via HuggingFace Datasets REST API (pure httpx)."
    )
    parser.add_argument(
        "--slices",
        nargs="+",
        choices=["ragbench", "rgb", "multihop"],
        default=["ragbench", "rgb", "multihop"],
        help="Benchmark slices to download.",
    )
    parser.add_argument(
        "--limit-per-slice",
        type=int,
        default=25,
        help="Maximum cases to save per slice (default: 25).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "data" / "benchmarks",
        help="Directory where {slice}.jsonl files will be written.",
    )
    args = parser.parse_args(argv)

    args.output_dir.mkdir(parents=True, exist_ok=True)
    total_written = 0

    with httpx.Client(follow_redirects=True) as client:
        for slice_name in args.slices:
            cases = download_slice(client, slice_name=slice_name, limit=max(1, args.limit_per_slice))
            out_path = args.output_dir / f"{slice_name}.jsonl"
            with out_path.open("w", encoding="utf-8") as fh:
                for case in cases:
                    fh.write(json.dumps(case.model_dump(mode="json"), ensure_ascii=False) + "\n")
            print(f"[ok] Wrote {len(cases)} {slice_name} cases -> {out_path}")
            total_written += len(cases)

    if total_written == 0:
        print(
            "[error] Zero cases were downloaded. Check network access or run with --smoke against the local fixture.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
