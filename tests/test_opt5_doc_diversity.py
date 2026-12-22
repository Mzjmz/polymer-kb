"""OPT-5.2 unit tests for per-document diversity capping in hybrid retrieval."""

from __future__ import annotations

from collections import Counter
from typing import Any

import pytest

from polymer_kb.query.retriever import (
    HybridRetriever,
    RetrievalConfig,
    select_diverse_ranked_hits,
)
from polymer_kb.sync.milvus_store import SearchHit


def _hit(doc_id: str, chunk_id: str, *, canonical_grade: str = "", **overrides: Any) -> SearchHit:
    data: dict[str, Any] = {
        "chunk_id": chunk_id,
        "score": 0.5,
        "chunk_kind": "parsed_chunk",
        "block_type": "text",
        "doc_id": doc_id,
        "block_id": f"{doc_id}_p1_text_{chunk_id}",
        "doc_type": "PAPER",
        "polymer_family": "PC",
        "canonical_grade": canonical_grade,
        "page_no": 1,
        "bbox_json": "[]",
        "trust_level": "raw_fact",
        "is_searchable": True,
        "scope_tag": "public",
        "header_context": "阻燃改性机理",
        "body_text": f"{doc_id} {chunk_id} flame retardant mechanism and mechanical strength.",
        "footnote_text": "",
        "searchable_text": "body",
        "exact_tokens": "",
        "channels": ("dense",),
    }
    data.update(overrides)
    return SearchHit(**data)


class _FakeStore:
    def __init__(self, hits: list[SearchHit]) -> None:
        self.hits = list(hits)
        self.calls: list[dict[str, Any]] = []

    def hybrid_search(self, query_text: str, **kwargs: Any) -> list[SearchHit]:
        self.calls.append({"query_text": query_text, **kwargs})
        top_k = int(kwargs.get("top_k") or 0)
        return list(self.hits[:top_k])


def _embed(texts: list[str]) -> list[list[float]]:
    return [[0.1, 0.2] for _ in texts]


def test_select_diverse_broad_multi_doc_pool() -> None:
    ranked = [
        (_hit("doc_A", "A1"), 0.95),
        (_hit("doc_A", "A2"), 0.92),
        (_hit("doc_A", "A3"), 0.90),
        (_hit("doc_A", "A4"), 0.88),
        (_hit("doc_A", "A5"), 0.85),
        (_hit("doc_B", "B1"), 0.82),
        (_hit("doc_B", "B2"), 0.78),
        (_hit("doc_C", "C1"), 0.75),
    ]
    selected = select_diverse_ranked_hits(
        ranked,
        top_k=5,
        max_chunks_per_doc=2,
        min_relevance_score=0.25,
        min_score_ratio=0.55,
    )
    assert [hit.chunk_id for hit, _score in selected] == ["A1", "A2", "B1", "B2", "C1"]
    counts = Counter(hit.doc_id for hit, _score in selected)
    assert counts == {"doc_A": 2, "doc_B": 2, "doc_C": 1}
    scores = [score for _hit, score in selected]
    assert scores == sorted(scores, reverse=True)


def test_select_diverse_relevance_guard_prevents_low_score_displacement() -> None:
    ranked = [
        (_hit("doc_A", "A1"), 0.95),
        (_hit("doc_A", "A2"), 0.90),
        (_hit("doc_A", "A3"), 0.85),
        (_hit("doc_A", "A4"), 0.80),
        (_hit("doc_A", "A5"), 0.75),
        (_hit("doc_B", "B1"), 0.30),  # below 0.95 * 0.55 = 0.5225
    ]
    selected = select_diverse_ranked_hits(
        ranked,
        top_k=5,
        max_chunks_per_doc=2,
        min_relevance_score=0.25,
        min_score_ratio=0.55,
    )
    assert [hit.chunk_id for hit, _score in selected] == ["A1", "A2", "A3", "A4", "A5"]
    assert all(hit.doc_id == "doc_A" for hit, _score in selected)


def test_select_diverse_backfills_when_fewer_docs_than_top_k() -> None:
    ranked = [
        (_hit("doc_A", "A1"), 0.95),
        (_hit("doc_A", "A2"), 0.90),
        (_hit("doc_A", "A3"), 0.85),
        (_hit("doc_B", "B1"), 0.80),
    ]
    selected = select_diverse_ranked_hits(
        ranked,
        top_k=5,
        max_chunks_per_doc=2,
        min_relevance_score=0.25,
        min_score_ratio=0.55,
    )
    assert [hit.chunk_id for hit, _score in selected] == ["A1", "A2", "A3", "B1"]


def test_select_diverse_disabled_when_none_or_edge_cases() -> None:
    ranked = [
        (_hit("doc_A", "A1"), 0.95),
        (_hit("doc_A", "A2"), 0.92),
        (_hit("doc_A", "A3"), 0.90),
        (_hit("doc_B", "B1"), 0.80),
    ]
    raw = select_diverse_ranked_hits(ranked, top_k=3, max_chunks_per_doc=None)
    assert [hit.chunk_id for hit, _score in raw] == ["A1", "A2", "A3"]
    assert select_diverse_ranked_hits([], top_k=5, max_chunks_per_doc=2) == []
    assert select_diverse_ranked_hits(ranked, top_k=0, max_chunks_per_doc=2) == []
    low = select_diverse_ranked_hits(
        [(_hit("doc_A", "A1"), 0.20), (_hit("doc_A", "A2"), 0.15), (_hit("doc_B", "B1"), 0.10)],
        top_k=3,
        max_chunks_per_doc=1,
        min_relevance_score=0.25,
        min_score_ratio=0.55,
    )
    assert [hit.chunk_id for hit, _score in low] == ["A1", "A2", "B1"]


def test_search_literature_bypasses_diversity_when_canonical_grade_set() -> None:
    hits = [
        _hit("doc_A", f"A{i}", canonical_grade="Zytel 70G33L")
        for i in range(1, 6)
    ] + [_hit("doc_B", "B1", canonical_grade="Zytel 70G33L")]
    score_map = {
        "A1": 0.95,
        "A2": 0.92,
        "A3": 0.90,
        "A4": 0.88,
        "A5": 0.85,
        "B1": 0.80,
    }
    seen_top_n: list[int | None] = []

    def rerank(_query: str, documents: list[str], top_n: int | None) -> list[tuple[int, float]]:
        seen_top_n.append(top_n)
        scored = []
        for idx, doc in enumerate(documents):
            for cid, score in score_map.items():
                if f" {cid} " in doc:
                    scored.append((idx, score))
                    break
        scored.sort(key=lambda item: -item[1])
        return scored[:top_n] if top_n is not None else scored

    retriever = HybridRetriever(_FakeStore(hits), _embed, rerank_fn=rerank)
    result = retriever.search_literature(
        "Zytel 70G33L mechanism",
        canonical_grade="Zytel 70G33L",
        alias_registry={},
    )
    assert result.abstained is False
    assert seen_top_n == [5]
    assert [item.chunk_id for item in result.items] == ["A1", "A2", "A3", "A4", "A5"]


def test_search_literature_end_to_end_diversity_and_experiment_configs() -> None:
    assert RetrievalConfig().max_chunks_per_doc == 2
    assert RetrievalConfig().diversity_min_score_ratio == pytest.approx(0.55)
    for exp_id in ("E0", "E1", "E2a", "E2b", "E3", "E4a"):
        assert RetrievalConfig.for_experiment(exp_id).max_chunks_per_doc is None  # type: ignore[arg-type]
    e4b = RetrievalConfig.for_experiment("E4b")
    assert e4b.max_chunks_per_doc == 2
    assert e4b.diversity_min_score_ratio == pytest.approx(0.55)

    hits = [
        _hit("doc_A", "A1"),
        _hit("doc_A", "A2"),
        _hit("doc_A", "A3"),
        _hit("doc_A", "A4"),
        _hit("doc_A", "A5"),
        _hit("doc_B", "B1"),
        _hit("doc_B", "B2"),
        _hit("doc_C", "C1"),
    ]
    score_map = {
        "A1": 0.95,
        "A2": 0.92,
        "A3": 0.90,
        "A4": 0.88,
        "A5": 0.85,
        "B1": 0.82,
        "B2": 0.78,
        "C1": 0.75,
    }
    captured: dict[str, Any] = {}

    def rerank(_query: str, documents: list[str], top_n: int | None) -> list[tuple[int, float]]:
        captured["doc_count"] = len(documents)
        captured["top_n"] = top_n
        scored = []
        for idx, doc in enumerate(documents):
            for cid, score in score_map.items():
                if f" {cid} " in doc:
                    scored.append((idx, score))
                    break
        return scored

    retriever = HybridRetriever(_FakeStore(hits), _embed, rerank_fn=rerank)
    result = retriever.search_literature(
        "阻燃剂改性对聚合物力学性能和阻燃性能有什么影响？",
        config=e4b,
        alias_registry={},
    )
    assert result.abstained is False
    assert captured["doc_count"] == len(hits)
    assert captured["top_n"] == len(hits)
    assert [item.chunk_id for item in result.items] == ["A1", "A2", "B1", "B2", "C1"]
    assert [item.rerank_score for item in result.items] == [0.95, 0.92, 0.82, 0.78, 0.75]
    assert len({item.doc_id for item in result.items}) == 3

    # Verify E3 keeps max_chunks_per_doc=None (raw top-5 from reranker).
    e3_result = retriever.search_literature(
        "阻燃剂改性对聚合物力学性能和阻燃性能有什么影响？",
        config=RetrievalConfig.for_experiment("E3"),
        alias_registry={},
    )
    assert captured["top_n"] == 5
    assert [item.chunk_id for item in e3_result.items] == ["A1", "A2", "A3", "A4", "A5"]
