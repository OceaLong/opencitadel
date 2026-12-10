from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.domain.models.knowledge_base import (
    ChunkLevel,
    KnowledgeBase,
    KnowledgeChunk,
    KnowledgeDocument,
)
from app.domain.models.knowledge_version import (
    KnowledgeBaseVersion,
    KnowledgeVersionState,
)
from app.domain.repositories.knowledge_base_repository import (
    VersionedKnowledgeChunk,
)
from app.domain.runtime_policy import (
    KnowledgeRerankPolicy,
    KnowledgeRetrievalPolicy,
    KnowledgeRetrievalRunPolicy,
)
from app.domain.services.knowledge_base.retriever import HybridRetriever
from tests.app.embedding_test_support import embedding_space

_POLICY = KnowledgeRetrievalRunPolicy(
    vector_enabled=True,
    graph_enabled=True,
    retrieval=KnowledgeRetrievalPolicy(),
    rerank=KnowledgeRerankPolicy(enabled=False),
)


class _FakeKbRepo:
    def __init__(self):
        self.get_kb = AsyncMock(return_value=KnowledgeBase(id="kb-1", name="Fixture"))
        self.vector_search_chunks = AsyncMock(return_value=[])
        self.bm25_search_chunks = AsyncMock(return_value=[])
        self.get_related_chunk_ids = AsyncMock(return_value=[])
        self.get_chunks_by_ids = AsyncMock(return_value=[])
        self.list_documents = AsyncMock(return_value=[])
        self.get_parents_by_ids = AsyncMock(return_value=[])
        self.vector_search_chunks_for_version = AsyncMock(return_value=[])
        self.bm25_search_chunks_for_version = AsyncMock(return_value=[])
        self.get_related_chunk_seeds_for_version = AsyncMock(return_value=[])
        self.get_chunks_by_ids_for_version = AsyncMock(return_value=[])
        self.get_parents_by_ids_for_version = AsyncMock(return_value=[])


class _FakeUow:
    def __init__(self, repo: _FakeKbRepo, *, graph_search: bool = False):
        self.knowledge_base = repo
        self.knowledge_version = MagicMock()
        self.knowledge_version.get_version = AsyncMock(
            return_value=KnowledgeBaseVersion(
                id="kbv1",
                knowledge_base_id="kb-1",
                state=KnowledgeVersionState.READY,
                capabilities={
                    "vector_search": True,
                    "graph_search": graph_search,
                },
                published_at=datetime.now(UTC),
                embedding_space=embedding_space(),
                embedding_space_digest=embedding_space().digest,
            )
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None


def _chunk(doc_id: str) -> KnowledgeChunk:
    return KnowledgeChunk(
        id="chunk-1",
        kb_id="kb-1",
        doc_id=doc_id,
        version_id="kbv1",
        content="人员能力画像",
        segmented_content="人员 能力 画像",
    )


def _doc(doc_id: str) -> KnowledgeDocument:
    return KnowledgeDocument(
        id=doc_id,
        kb_id="kb-1",
        title="人员手册",
    )


@pytest.mark.anyio
async def test_retriever_falls_back_to_bm25_when_embedding_fails():
    doc = _doc("doc-1")
    chunk = _chunk("doc-1")
    repo = _FakeKbRepo()
    repo.bm25_search_chunks_for_version.return_value = [
        VersionedKnowledgeChunk(
            chunk=chunk,
            document=doc,
            document_revision_id="revision1",
            score=0.9,
        )
    ]

    vector_service = MagicMock()
    vector_service.embed = AsyncMock(side_effect=TimeoutError("embedding timeout"))

    rerank = MagicMock()
    rerank.rerank = AsyncMock(side_effect=lambda query, candidates, top_k: candidates[:top_k])

    retriever = HybridRetriever(
        uow_factory=lambda: _FakeUow(repo),
        policy=_POLICY,
        vector_service=vector_service,
    )
    retriever._rerank = rerank

    response = await retriever.retrieve(
        "kb-1",
        "kbv1",
        "人员 能力 画像",
        limit=3,
    )

    vector_service.embed.assert_awaited_once()
    repo.vector_search_chunks_for_version.assert_not_awaited()
    repo.bm25_search_chunks_for_version.assert_awaited_once()
    assert len(response.items) == 1
    assert response.items[0].chunk.id == "chunk-1"
    assert response.degraded_reasons == ("EMBEDDING_UNAVAILABLE",)


def _parent(chunk_id: str, content: str, *, ordinal: int = 0) -> KnowledgeChunk:
    return KnowledgeChunk(
        id=chunk_id,
        kb_id="kb-1",
        doc_id="doc-1",
        version_id="kbv1",
        level=ChunkLevel.PARENT,
        content=content,
        ordinal=ordinal,
    )


def _child(chunk_id: str, parent_id: str, content: str) -> KnowledgeChunk:
    return KnowledgeChunk(
        id=chunk_id,
        kb_id="kb-1",
        doc_id="doc-1",
        version_id="kbv1",
        parent_id=parent_id,
        level=ChunkLevel.CHILD,
        content=content,
    )


def _versioned(chunk: KnowledgeChunk, score: float = 0.0) -> VersionedKnowledgeChunk:
    return VersionedKnowledgeChunk(
        chunk=chunk,
        document=_doc("doc-1"),
        document_revision_id="revision1",
        score=score,
    )


def _graph_retriever(repo: _FakeKbRepo) -> HybridRetriever:
    vector_service = MagicMock()
    vector_service.embed = AsyncMock(side_effect=TimeoutError("embedding unavailable"))
    return HybridRetriever(
        uow_factory=lambda: _FakeUow(repo, graph_search=True),
        policy=_POLICY,
        vector_service=vector_service,
    )


def _chunks_by_ids(records: list[VersionedKnowledgeChunk]):
    async def lookup(kb_id, version_id, chunk_ids):
        del kb_id, version_id
        return [record for record in records if record.chunk.id in chunk_ids]

    return lookup


def _relations_keyed_by_parent(relations: dict[str, list[str]]):
    """GraphBuilder stores relations with the PARENT chunk id; mimic that index."""

    async def related(kb_id, version_id, seed_ids, limit=20):
        del kb_id, version_id, limit
        return [(related_id, seed) for seed in seed_ids for related_id in relations.get(seed, [])]

    return related


@pytest.mark.anyio
async def test_graph_expansion_seeds_relations_with_parent_ids_and_returns_parent_content():
    repo = _FakeKbRepo()
    repo.bm25_search_chunks_for_version.return_value = [
        _versioned(_child("child-1", "parent-1", "child text"), score=0.9),
    ]
    repo.get_related_chunk_seeds_for_version = AsyncMock(
        side_effect=_relations_keyed_by_parent({"parent-1": ["parent-2"]})
    )
    repo.get_chunks_by_ids_for_version.side_effect = _chunks_by_ids(
        [_versioned(_parent("parent-2", "related parent text", ordinal=1))]
    )
    repo.get_parents_by_ids_for_version.return_value = [_parent("parent-1", "parent one text")]

    response = await _graph_retriever(repo).retrieve("kb-1", "kbv1", "question", limit=5)

    assert response.capabilities["graph_search"] is True
    assert "GRAPH_UNAVAILABLE" not in response.degraded_reasons
    assert [item.content for item in response.items] == [
        "parent one text",
        "related parent text",
    ]
    seed_item, expanded = response.items
    assert expanded.citation.chunk_id == "parent-2"
    assert expanded.citation.document_revision_id == "revision1"
    assert expanded.score == pytest.approx(seed_item.score * 0.5)
    repo.get_related_chunk_seeds_for_version.assert_awaited_once_with(
        "kb-1", "kbv1", ["parent-1"], limit=20
    )
    repo.get_chunks_by_ids_for_version.assert_awaited_once_with("kb-1", "kbv1", ["parent-2"])
    repo.get_parents_by_ids_for_version.assert_awaited_once_with("kb-1", "kbv1", ["parent-1"])


@pytest.mark.anyio
async def test_graph_expansion_scores_by_best_seed_and_orders_deterministically():
    repo = _FakeKbRepo()
    repo.bm25_search_chunks_for_version.return_value = [
        _versioned(_child("child-a", "parent-a", "a"), score=0.9),
        _versioned(_child("child-b", "parent-b", "b"), score=0.8),
    ]
    repo.get_related_chunk_seeds_for_version = AsyncMock(
        side_effect=_relations_keyed_by_parent(
            {
                # parent-y is listed first and twice; parent-a is a seed parent
                # already covered by child-a and must not be emitted again.
                "parent-a": ["parent-y", "parent-x", "parent-y", "parent-a"],
                "parent-b": ["parent-x"],
            }
        )
    )
    repo.get_chunks_by_ids_for_version.side_effect = _chunks_by_ids(
        [
            _versioned(_parent("parent-a", "A", ordinal=0)),
            _versioned(_parent("parent-y", "Y", ordinal=1)),
            _versioned(_parent("parent-x", "X", ordinal=2)),
        ]
    )
    repo.get_parents_by_ids_for_version.return_value = [
        _parent("parent-a", "A"),
        _parent("parent-b", "B"),
    ]

    response = await _graph_retriever(repo).retrieve("kb-1", "kbv1", "question", limit=10)

    assert [item.content for item in response.items] == ["A", "B", "X", "Y"]
    scores = {item.citation.chunk_id: item.score for item in response.items}
    assert scores["parent-x"] == pytest.approx(scores["parent-a"] * 0.5)
    assert scores["parent-y"] == pytest.approx(scores["parent-a"] * 0.5)
    assert scores["parent-x"] > 0
    assert scores["parent-y"] > 0
    repo.get_related_chunk_seeds_for_version.assert_awaited_once_with(
        "kb-1", "kbv1", ["parent-a", "parent-b"], limit=20
    )
    repo.get_chunks_by_ids_for_version.assert_awaited_once_with(
        "kb-1", "kbv1", ["parent-x", "parent-y"]
    )
