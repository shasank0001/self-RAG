from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.core.pipeline_config import SelfRagConfig
from app.models.item import ItemSourceType
from app.pipeline.nodes.retrieval import expand_and_deduplicate_context, retrieval_node
from app.pipeline.state import GraphState, RetrievedDocument, SelectedBin
from app.router.embedding_router import EmbeddingRouter
from app.services.ingestion.chunking import build_chunks, estimate_tokens
from app.services.ingestion.vector_index import InMemoryVectorIndex, PgVectorIndex, VectorPayload
from app.services.retrieval.reranker import NoOpReranker


def test_estimate_tokens_handles_empty_prose_and_identifiers() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("   \n\t ") == 0
    prose_tokens = estimate_tokens("PostgreSQL pgvector HNSW indexing speeds up cosine similarity search.")
    assert 8 <= prose_tokens <= 20
    ident_tokens = estimate_tokens("selfrag_v2_parent_child_retrieval_expansion_config")
    assert ident_tokens >= 4


def test_token_aware_parent_child_chunking_groups_children_and_preserves_code_tables() -> None:
    para = " ".join(["Distributed consensus protocols require quorum agreement across replicas."] * 22)
    code_block = "```sql\nCREATE INDEX ix_vec ON document_chunks USING hnsw (embedding vector_cosine_ops);\n```"
    table_block = "| Mode | Latency | Verification |\n| --- | --- | --- |\n| fast | low | rerank |\n| strict | high | full |"

    markdown = "\n\n".join(
        [
            "# Consensus Architecture",
            para,
            para,
            code_block,
            para,
            "# Verification Modes",
            table_block,
        ]
    )

    chunks = build_chunks(
        text=markdown,
        item_id=uuid4(),
        bin_id=uuid4(),
        source_name="architecture.md",
        source_type=ItemSourceType.UPLOAD,
        content_hash="hash-v2",
        settings=Settings(CHILD_CHUNK_TOKENS=260, CHILD_CHUNK_OVERLAP_TOKENS=30, PARENT_CHUNK_TOKENS=950),
    )

    assert len(chunks) >= 4
    # Every chunk has parent_chunk_id, parent_text, and positive token_count
    for chunk in chunks:
        assert chunk.parent_chunk_id is not None
        assert chunk.parent_text is not None
        assert chunk.token_count > 0
        assert chunk.metadata["parent_chunk_id"] == chunk.parent_chunk_id
        assert chunk.metadata["token_count"] == chunk.token_count

    # Contiguous children in section 1 share a parent group containing all of them
    sec1_chunks = [c for c in chunks if c.metadata.get("section_heading") == "Consensus Architecture"]
    assert len(sec1_chunks) >= 3
    parent_ids = {c.parent_chunk_id for c in sec1_chunks}
    assert len(parent_ids) < len(sec1_chunks)
    shared_parent_id = sec1_chunks[0].parent_chunk_id
    grouped = [c for c in sec1_chunks if c.parent_chunk_id == shared_parent_id]
    assert len(grouped) >= 2
    assert all(c.parent_text == grouped[0].parent_text for c in grouped)
    for c in grouped:
        assert c.text in (c.parent_text or "")

    # Code block & table remained atomic
    assert any(c.metadata.get("has_code") is True and "CREATE INDEX ix_vec" in c.text for c in chunks)
    assert any(c.metadata.get("has_table") is True and "| strict | high | full |" in c.text for c in chunks)

    # Distinct section gets distinct parent_chunk_id
    sec2_chunks = [c for c in chunks if c.metadata.get("section_heading") == "Verification Modes"]
    assert len(sec2_chunks) == 1
    assert sec2_chunks[0].parent_chunk_id not in parent_ids


@pytest.mark.asyncio
async def test_retrieval_expands_parent_text_and_deduplicates_children_keeping_best_chunk_id() -> None:
    bin_id = uuid4()
    item_id = uuid4()
    selected = SelectedBin(
        id=bin_id,
        title="Runbooks",
        vector_namespace="ns-parent-dedup",
        embedding_provider="deterministic",
        embedding_model="det",
        embedding_dimensions=8,
    )
    index = InMemoryVectorIndex()
    embed_router = EmbeddingRouter()
    qvec, _ = await embed_router.embed_query(query="database failover steps", selected_bins=[selected])

    parent_text = "Step 1: Drain traffic.\n\nStep 2: Promote standby replica.\n\nStep 3: Verify replication lag."
    await index.upsert(
        namespace="ns-parent-dedup",
        vectors=[
            VectorPayload(
                id="child-1",
                values=qvec,
                metadata={
                    "bin_id": str(bin_id),
                    "item_id": str(item_id),
                    "chunk_id": "child-1",
                    "chunk_index": 0,
                    "source_name": "failover.md",
                    "chunk_text": "Step 1: Drain traffic.",
                    "parent_chunk_id": f"{item_id}:p0:aaa",
                },
                parent_chunk_id=f"{item_id}:p0:aaa",
                parent_text=parent_text,
            ),
            VectorPayload(
                id="child-2",
                values=qvec,
                metadata={
                    "bin_id": str(bin_id),
                    "item_id": str(item_id),
                    "chunk_id": "child-2",
                    "chunk_index": 1,
                    "source_name": "failover.md",
                    "chunk_text": "Step 2: Promote standby replica.",
                    "parent_chunk_id": f"{item_id}:p0:aaa",
                },
                parent_chunk_id=f"{item_id}:p0:aaa",
                parent_text=parent_text,
            ),
        ],
    )

    result = await retrieval_node(
        GraphState(user_query="database failover steps", selected_bins=[selected]),
        vector_index=index,
        embedding_router=embed_router,
        pipeline_config=SelfRagConfig(),
        reranker=NoOpReranker(),
    )

    docs = result["retrieved_documents"]
    assert len(docs) == 1
    assert docs[0].chunk_id in {"child-1", "child-2"}
    assert docs[0].chunk_text == parent_text
    assert docs[0].metadata["context_expanded"] == "parent"
    assert "child_chunk_text" in docs[0].metadata
    assert "parent_text" not in docs[0].metadata


@pytest.mark.asyncio
async def test_sibling_window_fallback_expands_legacy_chunks_and_merges_overlaps() -> None:
    bin_id = uuid4()
    item_id = uuid4()
    selected = SelectedBin(
        id=bin_id,
        title="Legacy Docs",
        vector_namespace="ns-legacy",
        embedding_provider="deterministic",
        embedding_model="det",
        embedding_dimensions=4,
    )
    index = InMemoryVectorIndex()
    legacy_texts = [
        "Chunk zero intro.",
        "Chunk one core detail.",
        "Chunk two follow-up detail.",
        "Chunk three closing note.",
        "Chunk four unrelated bridge.",
        "Chunk five distant appendix.",
        "Chunk six final appendix.",
    ]
    await index.upsert(
        namespace="ns-legacy",
        vectors=[
            VectorPayload(
                id=f"leg-{i}",
                values=[1.0, 0.0, 0.0, 0.0],
                metadata={
                    "bin_id": str(bin_id),
                    "item_id": str(item_id),
                    "chunk_id": f"leg-{i}",
                    "chunk_index": i,
                    "source_name": "legacy.pdf",
                    "chunk_text": txt,
                },
            )
            for i, txt in enumerate(legacy_texts)
        ],
    )

    # Retrieved child 1 (score 0.95), child 2 (score 0.85, overlaps child 1's window), and child 5 (score 0.70, disjoint)
    candidates = [
        RetrievedDocument(
            chunk_id="leg-1",
            chunk_text=legacy_texts[1],
            item_id=item_id,
            item_name="legacy.pdf",
            bin_id=bin_id,
            bin_title="Legacy Docs",
            score=0.95,
            metadata={"chunk_index": 1, "item_id": str(item_id)},
        ),
        RetrievedDocument(
            chunk_id="leg-2",
            chunk_text=legacy_texts[2],
            item_id=item_id,
            item_name="legacy.pdf",
            bin_id=bin_id,
            bin_title="Legacy Docs",
            score=0.85,
            metadata={"chunk_index": 2, "item_id": str(item_id)},
        ),
        RetrievedDocument(
            chunk_id="leg-5",
            chunk_text=legacy_texts[5],
            item_id=item_id,
            item_name="legacy.pdf",
            bin_id=bin_id,
            bin_title="Legacy Docs",
            score=0.70,
            metadata={"chunk_index": 5, "item_id": str(item_id)},
        ),
    ]

    expanded = await expand_and_deduplicate_context(
        candidates,
        vector_index=index,
        bin_lookup={str(bin_id): selected},
        sibling_window=1,
    )

    assert len(expanded) == 2

    # First entry merges windows {0,1,2} and {1,2,3} into {0,1,2,3} with winning child id "leg-1"
    assert expanded[0].chunk_id == "leg-1"
    assert expanded[0].score == 0.95
    assert expanded[0].metadata["context_expanded"] == "sibling_window"
    assert expanded[0].metadata["sibling_window_indices"] == [0, 1, 2, 3]
    assert expanded[0].metadata["child_chunk_text"] == "Chunk one core detail."
    assert expanded[0].chunk_text == "\n\n".join(legacy_texts[0:4])
    assert expanded[0].chunk_text.count("Chunk one core detail.") == 1

    # Second entry expands {4,5,6} with winning child id "leg-5"
    assert expanded[1].chunk_id == "leg-5"
    assert expanded[1].metadata["sibling_window_indices"] == [4, 5, 6]
    assert expanded[1].chunk_text == "\n\n".join(legacy_texts[4:7])


@pytest.mark.asyncio
async def test_pgvector_index_fetch_sibling_chunks_batches_single_query() -> None:
    item_id = uuid4()
    executed_stmts: list[Any] = []

    class _FakeResult:
        def all(self) -> list[Any]:
            return [
                SimpleNamespace(item_id=item_id, chunk_index=0, chunk_text="zero"),
                SimpleNamespace(item_id=item_id, chunk_index=1, chunk_text="one"),
                SimpleNamespace(item_id=item_id, chunk_index=2, chunk_text="two"),
            ]

    class _FakeSession:
        async def __aenter__(self) -> _FakeSession:
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            return False

        async def execute(self, stmt: Any) -> _FakeResult:
            executed_stmts.append(stmt)
            return _FakeResult()

    pg_index = PgVectorIndex(session_factory=lambda: _FakeSession())  # type: ignore[arg-type]
    siblings = await pg_index.fetch_sibling_chunks(
        namespace="ns-pg",
        requests=[(item_id, 1)],
        window=1,
    )

    assert len(executed_stmts) == 1
    assert siblings == {
        (item_id, 0): "zero",
        (item_id, 1): "one",
        (item_id, 2): "two",
    }
