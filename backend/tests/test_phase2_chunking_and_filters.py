from __future__ import annotations

from uuid import uuid4

import pytest

from app.core.config import Settings
from app.core.pipeline_config import SelfRagConfig
from app.models.item import ItemSourceType
from app.pipeline.nodes.retrieval import retrieval_node
from app.pipeline.state import GraphState, SelectedBin
from app.router.embedding_router import EmbeddingRouter
from app.services.ingestion.chunking import build_chunks
from app.services.ingestion.vector_index import InMemoryVectorIndex, VectorPayload
from app.services.retrieval.filters import RetrievalFilters, extract_auto_filters


def test_structure_aware_chunking_preserves_headings_code_blocks_and_tables() -> None:
    markdown = "\n".join(
        [
            "# Primary Failover",
            "",
            "## Step 1: Drain Traffic",
            "",
            "Pause background workers before switching primaries.",
            "",
            "```bash",
            "# This comment inside code must not start a new heading",
            "pg_ctl promote -D /var/lib/postgresql/data",
            "```",
            "",
            "## Step 2: Verify Metrics",
            "",
            "| Metric | Target |",
            "| --- | --- |",
            "| Replication lag | 0ms |",
            "| Error rate | <0.1% |",
        ]
    )
    chunks = build_chunks(
        text=markdown,
        item_id=uuid4(),
        bin_id=uuid4(),
        source_name="oncall_failover.md",
        source_type=ItemSourceType.UPLOAD,
        content_hash="abc123",
        settings=Settings(CHUNK_SIZE=350, CHUNK_OVERLAP=40),
        version_number=2,
    )

    assert len(chunks) == 2
    assert chunks[0].metadata["section_heading"] == "Step 1: Drain Traffic"
    assert chunks[0].metadata["section_path"] == "Primary Failover > Step 1: Drain Traffic"
    assert chunks[0].metadata["file_ext"] == ".md"
    assert chunks[0].metadata["has_code"] is True
    assert "pg_ctl promote" in chunks[0].text
    assert chunks[0].embedding_text.startswith("[Source: oncall_failover.md | Section: Primary Failover > Step 1: Drain Traffic]")

    assert chunks[1].metadata["section_heading"] == "Step 2: Verify Metrics"
    assert chunks[1].metadata["has_table"] is True
    assert "| Replication lag | 0ms |" in chunks[1].text


def test_extract_auto_filters_detects_filename_extension_and_connector() -> None:
    by_file = extract_auto_filters("In `pgvector_runbook.md`, how do I fix ERR_PGVEC_409?")
    assert by_file.source_name == "pgvector_runbook.md"
    assert by_file.to_metadata_filter() == {"source_name": "pgvector_runbook.md"}

    by_ext = extract_auto_filters("Summarize the incident response guide in the PDFs")
    assert by_ext.file_ext == ".pdf"

    no_false_positive = extract_auto_filters("How do I export a report to PDF?")
    assert no_false_positive.file_ext is None

    by_source = extract_auto_filters("What did we document in Notion about onboarding?")
    assert by_source.source_type == "notion"

    plain = extract_auto_filters("How does Reciprocal Rank Fusion work?")
    assert plain.is_empty() is True


@pytest.mark.asyncio
async def test_retrieval_node_applies_explicit_and_auto_filters_with_safe_fallback() -> None:
    bin_id = uuid4()
    selected = SelectedBin(
        id=bin_id,
        title="Engineering",
        vector_namespace="ns-filter-test",
        embedding_provider="deterministic",
        embedding_model="det",
        embedding_dimensions=8,
    )
    index = InMemoryVectorIndex()
    embed_router = EmbeddingRouter()
    vec, _ = await embed_router.embed_query(query="failover steps", selected_bins=[selected])

    await index.upsert(
        namespace="ns-filter-test",
        vectors=[
            VectorPayload(
                id="c-md",
                values=vec,
                metadata={
                    "bin_id": str(bin_id),
                    "item_id": str(uuid4()),
                    "chunk_id": "c-md",
                    "source_name": "runbook.md",
                    "source_type": "upload",
                    "file_ext": ".md",
                    "chunk_text": "Failover steps in markdown runbook.",
                },
            ),
            VectorPayload(
                id="c-pdf",
                values=vec,
                metadata={
                    "bin_id": str(bin_id),
                    "item_id": str(uuid4()),
                    "chunk_id": "c-pdf",
                    "source_name": "handbook.pdf",
                    "source_type": "upload",
                    "file_ext": ".pdf",
                    "chunk_text": "Failover steps in PDF handbook.",
                },
            ),
        ],
    )

    config = SelfRagConfig()

    # 1. Explicit filter narrows strictly to .pdf
    explicit_res = await retrieval_node(
        GraphState(
            user_query="failover steps",
            selected_bins=[selected],
            retrieval_filters=RetrievalFilters(file_ext="pdf"),
        ),
        vector_index=index,
        embedding_router=embed_router,
        pipeline_config=config,
    )
    assert [doc.chunk_id for doc in explicit_res["retrieved_documents"]] == ["c-pdf"]

    # 2. Auto filter narrows to runbook.md when mentioned in query
    auto_hit = await retrieval_node(
        GraphState(user_query="What are the failover steps in runbook.md?", selected_bins=[selected]),
        vector_index=index,
        embedding_router=embed_router,
        pipeline_config=config,
    )
    assert [doc.chunk_id for doc in auto_hit["retrieved_documents"]] == ["c-md"]

    # 3. Auto filter safely falls back to unfiltered search when mentioned filename isn't found
    auto_fallback = await retrieval_node(
        GraphState(user_query="What are the failover steps in missing_file.md?", selected_bins=[selected]),
        vector_index=index,
        embedding_router=embed_router,
        pipeline_config=config,
    )
    assert len(auto_fallback["retrieved_documents"]) == 2
