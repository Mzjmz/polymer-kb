"""Comprehensive unit & integration tests for W9-06 fusion, rerank, CRAG, MMR, and neighbor expansion."""

from __future__ import annotations

import random
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import pytest

from polymer_kb.domain.bilingual import QueryPlan
from polymer_kb.query.answerer import _passage, _render_passage
from polymer_kb.query.reranker import (
    DEFAULT_POLYMER_RERANK_INSTRUCT,
    _clip_semantic,
    dashscope_reranker,
    format_rerank_document,
    recommended_rerank_thresholds,
)
from polymer_kb.query.retriever import (
    EvidenceItem,
    HybridRetriever,
    RetrievalConfig,
    _channel_weights,
    _expand_adjacent_context,
    _mmr_deduplicate_ranked,
    fuse_channel_hits,
    merge_cross_lingual_hits,
    select_diverse_ranked_hits,
)
from polymer_kb.sync.milvus_store import SearchHit


def _hit(
    chunk_id: str,
    *,
    score: float = 0.5,
    doc_id: str = "doc-1",
    polymer_family: str = "PA66",
    canonical_grade: str = "",
    doc_type: str = "PAPER",
    chunk_kind: str = "parsed_chunk",
    block_type: str = "text",
    header_context: str = "Results",
    body_text: str | None = None,
    footnote_text: str = "",
    channels: tuple[str, ...] = ("dense",),
    scope_tag: str = "public",
) -> SearchHit:
    body = (
        body_text
        if body_text is not None
        else f"Chunk {chunk_id} describes polymer composite flame retardancy mechanism."
    )
    return SearchHit(
        chunk_id=chunk_id,
        score=score,
        chunk_kind=chunk_kind,
        block_type=block_type,
        doc_id=doc_id,
        block_id=f"blk_{chunk_id}",
        doc_type=doc_type,
        polymer_family=polymer_family,
        canonical_grade=canonical_grade,
        page_no=1,
        bbox_json="[]",
        trust_level="model_extracted",
        is_searchable=True,
        scope_tag=scope_tag,
        header_context=header_context,
        body_text=body,
        footnote_text=footnote_text,
        searchable_text=body,
        exact_tokens="",
        channels=channels,
    )


@dataclass
class _FakeRerankItem:
    index: int
    relevance_score: float


@dataclass
class _FakeRerankResp:
    results: list[_FakeRerankItem]


class _FakeQwenRerankClient:
    def __init__(self, score_fn: Any) -> None:
        self.score_fn = score_fn
        self.calls: list[dict[str, Any]] = []

    def rerank(
        self,
        query: str,
        documents: Sequence[str],
        model_id: str = "qwen3.7-text-rerank",
        top_n: int | None = None,
        instruct: str | None = None,
    ) -> _FakeRerankResp:
        docs = list(documents)
        self.calls.append(
            {
                "query": query,
                "documents": docs,
                "model_id": model_id,
                "top_n": top_n,
                "instruct": instruct,
            }
        )
        scored = [
            _FakeRerankItem(index=i, relevance_score=float(self.score_fn(query, d)))
            for i, d in enumerate(docs)
        ]
        scored.sort(key=lambda item: (-item.relevance_score, item.index))
        if top_n is not None:
            scored = scored[:top_n]
        return _FakeRerankResp(results=scored)


class _LegacyNoInstructRerankClient:
    def __init__(self) -> None:
        self.calls: int = 0

    def rerank(
        self,
        query: str,
        documents: Sequence[str],
        model_id: str = "gte-rerank-v2",
        top_n: int | None = None,
    ) -> _FakeRerankResp:
        self.calls += 1
        return _FakeRerankResp(
            results=[_FakeRerankItem(index=i, relevance_score=0.8 - 0.1 * i) for i in range(len(documents))]
        )


# ---------------------------------------------------------------------------
# 1. Reranker: semantic clipping, identity prefix, instruct, pairwise cache
# ---------------------------------------------------------------------------


def test_clip_semantic_never_splits_number_unit_and_respects_budget() -> None:
    prefix = "Polymer tensile testing showed excellent reproducibility across specimens. "
    # Position `185.6 MPa` right around the truncation limit
    filler = "a" * (100 - len(prefix) - 4)
    text = f"{prefix}{filler} 185.6 MPa after annealing at 220 °C."
    limit = len(prefix) + len(filler) + 7  # inside `185.6 MPa`
    clipped = _clip_semantic(text, limit)
    assert len(clipped) <= limit
    assert "185.6" not in clipped or "185.6 MPa" in clipped
    assert not clipped.endswith("185.")
    assert not clipped.endswith("185.6")

    # Sentence boundary preferred in final 20% window
    s1 = "First sentence describes char layer formation clearly. "
    s2 = "Second sentence describes gas-phase radical scavenging mechanism in epoxy resin."
    combined = s1 + s2
    sent_limit = len(s1) + 10
    assert sent_limit >= int(sent_limit * 0.8)
    sent_clipped = _clip_semantic(combined, sent_limit)
    assert sent_clipped == s1.rstrip()
    assert len(sent_clipped) <= sent_limit

    # Hard fallback when no boundary exists in window (like 'B' * 6000)
    solid = "B" * 6000
    assert _clip_semantic(solid, 2300) == "B" * 2300


def test_format_rerank_document_identity_prefix_only_when_missing() -> None:
    h_missing = _hit(
        "c1",
        polymer_family="EPOXY",
        canonical_grade="Epon 828",
        doc_type="TDS",
        header_context="Mechanical Properties",
    )
    doc = format_rerank_document(h_missing)
    assert doc.startswith("[Meta]\nEPOXY | Epon 828 | TDS\n[Header]\nMechanical Properties")

    h_present = _hit(
        "c2",
        polymer_family="PA66",
        canonical_grade="Zytel 70G33L",
        doc_type="TDS",
        header_context="PA66 Zytel 70G33L TDS Overview",
    )
    doc2 = format_rerank_document(h_present)
    assert "[Meta]" not in doc2
    assert doc2.startswith("[Header]\nPA66 Zytel 70G33L TDS Overview")


def test_dashscope_reranker_instruct_guard_and_order_independent_cache() -> None:
    scores = {"doc_alpha": 0.91, "doc_beta": 0.42, "doc_gamma": 0.77, "doc_delta": 0.15}
    client = _FakeQwenRerankClient(
        lambda _q, d: next((v for k, v in scores.items() if k in d), 0.1)
    )
    rerank_fn = dashscope_reranker(client, model_id="qwen3.7-text-rerank")  # type: ignore[arg-type]
    assert rerank_fn._rerank_model_id == "qwen3.7-text-rerank"  # type: ignore[attr-defined]
    assert rerank_fn._supports_unified_cross_lingual is True  # type: ignore[attr-defined]
    assert rerank_fn._rerank_instruct == DEFAULT_POLYMER_RERANK_INSTRUCT  # type: ignore[attr-defined]

    docs = ["doc_alpha", "doc_beta", "doc_gamma", "doc_delta", "doc_alpha"]  # duplicate!
    res1 = rerank_fn("query1", docs, 3)
    assert len(client.calls) == 1
    # Dedup sent only 4 unique docs upstream
    assert len(client.calls[0]["documents"]) == 4
    assert client.calls[0]["top_n"] == 4
    assert client.calls[0]["instruct"] == DEFAULT_POLYMER_RERANK_INSTRUCT
    # Duplicate `doc_alpha` at index 0 and 4 both keep score 0.91
    assert res1[0] == (0, 0.91)
    assert res1[1] == (4, 0.91)
    assert res1[2] == (2, 0.77)

    # Shuffling input docs produces 100% cache hit (0 upstream API calls!)
    shuffled = ["doc_delta", "doc_gamma", "doc_alpha", "doc_beta"]
    random.Random(42).shuffle(shuffled)
    res2 = rerank_fn("query1", shuffled, 4)
    assert len(client.calls) == 1
    assert [s for _i, s in res2] == [0.91, 0.77, 0.42, 0.15]
    cache = rerank_fn._rerank_cache  # type: ignore[attr-defined]
    assert cache.hits >= 4

    # Legacy mock client without `instruct` parameter never fails with TypeError
    legacy_client = _LegacyNoInstructRerankClient()
    legacy_fn = dashscope_reranker(legacy_client, model_id="qwen3.7-text-rerank")  # type: ignore[arg-type]
    out_legacy = legacy_fn("q", ["a", "b"], 2)
    assert len(out_legacy) == 2
    assert legacy_client.calls == 1

    # gte-rerank-v2 leaves instruct=None and unified flag False
    gte_client = _FakeQwenRerankClient(lambda _q, _d: 0.5)
    gte_fn = dashscope_reranker(gte_client, model_id="gte-rerank-v2")  # type: ignore[arg-type]
    assert gte_fn._supports_unified_cross_lingual is False  # type: ignore[attr-defined]
    assert gte_fn._rerank_instruct is None  # type: ignore[attr-defined]
    gte_fn("q", ["x"], 1)
    assert gte_client.calls[0]["instruct"] is None


def test_recommended_rerank_thresholds_calibrated() -> None:
    import json
    from pathlib import Path

    report = json.loads(Path("docs/w9_06_qwen37_rerank_calibration.json").read_text(encoding="utf-8"))
    for model_id in ("qwen3.7-text-rerank", "qwen3-rerank"):
        rec = report["models"][model_id]["recommended_thresholds"]
        actual = recommended_rerank_thresholds(model_id)
        assert actual == (rec["tau_low"], rec["tau_high"], rec["tau_floor"])
        assert actual[2] < actual[0] < actual[1]

    assert recommended_rerank_thresholds("qwen3.7-text-rerank") == (0.65, 0.90, 0.42)
    assert recommended_rerank_thresholds("qwen3-rerank") == (0.74, 0.90, 0.64)
    assert recommended_rerank_thresholds("gte-rerank-v2") == (0.25, 0.45, 0.15)
    assert recommended_rerank_thresholds(None) == (0.25, 0.45, 0.15)
    assert recommended_rerank_thresholds("unknown-model") == (0.25, 0.45, 0.15)


# ---------------------------------------------------------------------------
# 2. Intra-language DBSF / RRF fusion, dynamic weights, soft family boost
# ---------------------------------------------------------------------------


def test_dynamic_channel_weights_exact_code_vs_semantic() -> None:
    assert _channel_weights("Zytel 70G33L PA66 tensile strength") == {
        "dense": 0.35,
        "bm25": 0.30,
        "exact": 0.35,
    }
    assert _channel_weights("环氧树脂的凝聚相阻燃机理是什么？") == {
        "dense": 0.55,
        "bm25": 0.35,
        "exact": 0.10,
    }


def test_fuse_channel_hits_dbsf_rrf_fallback_provenance_and_soft_boost() -> None:
    # Large channel (>= 8 hits, varying scores) -> DBSF 3σ normalization
    dense_hits = [
        _hit(f"d{i}", score=0.95 - 0.08 * i, polymer_family="PA66" if i == 2 else "PC", channels=("dense",))
        for i in range(10)
    ]
    # Small channel (< 8 hits) -> RRF fallback (k=25)
    exact_hits = [
        _hit("d2", score=1.0, polymer_family="PA66", channels=("exact",)),
        _hit("e_only", score=1.0, polymer_family="EPOXY", channels=("exact",)),
    ]
    fused = fuse_channel_hits(
        {"dense": dense_hits, "exact": exact_hits},
        weights={"dense": 0.55, "bm25": 0.35, "exact": 0.10},
        rrf_k=25,
        dbsf_min_hits=8,
        soft_families=("PA66",),
        soft_family_boost=0.08,
        limit=11,
    )
    by_id = {h.chunk_id: h for h in fused}
    # Real provenance ONLY — `bm25` never returned any hit so never appears
    assert by_id["d0"].channels == ("dense",)
    assert by_id["d2"].channels == ("dense", "exact")
    assert by_id["e_only"].channels == ("exact",)
    # Soft family boost is boost-only: PC and EPOXY hits are NOT hard-filtered
    assert "d0" in by_id
    assert "e_only" in by_id
    # d2 got dense DBSF + exact RRF rank-1 + +0.08 soft family boost
    assert by_id["d2"].score > by_id["d0"].score

    # Constant scores in a >= 8 channel gracefully fall back to RRF
    const_hits = [_hit(f"c{i}", score=0.5, channels=("bm25",)) for i in range(10)]
    const_fused = fuse_channel_hits(
        {"bm25": const_hits},
        weights={"bm25": 1.0},
        rrf_k=25,
        dbsf_min_hits=8,
    )
    assert const_fused[0].score == pytest.approx(1.0)
    assert const_fused[0].score > const_fused[1].score > const_fused[-1].score


# ---------------------------------------------------------------------------
# 3. Cross-language Max-Dominant fusion invariant & pre-rerank doc cap
# ---------------------------------------------------------------------------


def test_merge_cross_lingual_hits_monolingual_rank1_beats_bilingual_rank20() -> None:
    # 20 hits in ZH and 20 hits in EN with linear scores from 1.0 down to 0.05
    zh_branch = [
        _hit("mono_rank1", score=1.0, doc_id="doc-mono", channels=("dense",))
    ] + [
        _hit(f"zh_{i}", score=0.95 - 0.045 * i, doc_id=f"doc-z{i}", channels=("dense",))
        for i in range(1, 19)
    ] + [_hit("bi_rank20", score=0.15, doc_id="doc-bi", channels=("bm25",))]

    en_branch = [
        _hit(f"en_{i}", score=0.95 - 0.045 * i, doc_id=f"doc-e{i}", channels=("dense",))
        for i in range(19)
    ] + [_hit("bi_rank20", score=0.15, doc_id="doc-bi", channels=("exact",))]

    merged = merge_cross_lingual_hits(
        [zh_branch, en_branch],
        secondary_weight=0.15,
        sparse_branch_min_hits=3,
        pre_rerank_doc_cap=5,
        limit=50,
    )
    by_id = {h.chunk_id: h for h in merged}
    # Mathematical invariant: monolingual rank-1 (1.0) > bilingual rank-20 (~0.0 + 0.15*0.0)
    assert by_id["mono_rank1"].score == pytest.approx(1.0)
    assert by_id["bi_rank20"].score < 0.20
    assert by_id["mono_rank1"].score > by_id["bi_rank20"].score
    assert merged[0].chunk_id == "mono_rank1"
    # Real provenance unioned across both branches
    assert by_id["bi_rank20"].channels == ("bm25", "exact")


def test_merge_cross_lingual_sparse_branch_and_pre_rerank_doc_cap() -> None:
    # Sole hit in a sparse branch (len=1 < 3) is NOT demoted as primary!
    sparse_branch = [_hit("sole_star", score=0.88, doc_id="doc-star", channels=("exact",))]
    main_branch = [_hit(f"m{i}", score=0.9 - 0.05 * i, doc_id="doc-spam", channels=("dense",)) for i in range(10)]
    other_branch = [_hit(f"o{i}", score=0.85 - 0.05 * i, doc_id=f"doc-o{i}", channels=("bm25",)) for i in range(6)]

    merged = merge_cross_lingual_hits(
        [sparse_branch, main_branch, other_branch],
        secondary_weight=0.15,
        sparse_branch_min_hits=3,
        pre_rerank_doc_cap=5,
        limit=12,
    )
    by_id = {h.chunk_id: h for h in merged}
    assert by_id["sole_star"].score == pytest.approx(1.0)
    counts = Counter(h.doc_id for h in merged)
    # Pre-rerank cap of 5 per doc when enough other docs exist
    assert counts["doc-spam"] <= 5
    assert len(merged) == 12

    # Graceful backfill fills up to limit when fewer other docs exist
    backfilled = merge_cross_lingual_hits(
        [sparse_branch, main_branch],
        secondary_weight=0.15,
        sparse_branch_min_hits=3,
        pre_rerank_doc_cap=5,
        limit=8,
    )
    assert len(backfilled) == 8


# ---------------------------------------------------------------------------
# 4. Per-item relevance floor & MMR near-duplicate suppression
# ---------------------------------------------------------------------------


def test_select_diverse_per_item_floor_blocks_garbage_backfill() -> None:
    ranked = [
        (_hit("A1", doc_id="doc_A"), 0.92),
        (_hit("A2", doc_id="doc_A"), 0.85),
        (_hit("B1", doc_id="doc_B"), 0.70),
        (_hit("garbage1", doc_id="doc_C"), 0.02),
        (_hit("garbage2", doc_id="doc_D"), 0.18),
    ]
    selected = select_diverse_ranked_hits(
        ranked,
        top_k=5,
        max_chunks_per_doc=2,
        min_relevance_score=0.46,
        min_score_ratio=0.55,
        per_item_min_score_floor=0.30,
        per_item_min_ratio=0.45,
        enforce_per_item_floor=True,
    )
    # Floor = max(0.30, 0.45 * 0.92 = 0.414) = 0.414 -> blocks 0.02 and 0.18!
    assert [h.chunk_id for h, _s in selected] == ["A1", "A2", "B1"]

    # Also applies when max_chunks_per_doc is None
    selected_no_cap = select_diverse_ranked_hits(
        ranked,
        top_k=5,
        max_chunks_per_doc=None,
        per_item_min_score_floor=0.30,
        per_item_min_ratio=0.45,
        enforce_per_item_floor=True,
    )
    assert [h.chunk_id for h, _s in selected_no_cap] == ["A1", "A2", "B1"]


def test_mmr_deduplicates_near_identical_chunks() -> None:
    clone_a = _hit(
        "abs",
        body_text="Phosphorus containing main chain benzoxazine dramatically improves flame retardancy of epoxy resin matrix by compact char layer formation.",
    )
    clone_b = _hit(
        "conc",
        body_text="Phosphorus containing main chain benzoxazine improves flame retardancy of epoxy resin matrix by compact char layer formation.",
    )
    distinct = _hit(
        "mech",
        body_text="Thermogravimetric analysis revealed two stage degradation kinetics with lowered peak heat release rate.",
    )
    deduped = _mmr_deduplicate_ranked(
        [(clone_a, 0.95), (clone_b, 0.93), (distinct, 0.80)],
        jaccard_threshold=0.78,
        top_k=5,
    )
    assert [h.chunk_id for h, _s in deduped] == ["abs", "mech"]


# ---------------------------------------------------------------------------
# 5. Unified single-call rerank + bidirectional QueryPlanner + CRAG rescue
# ---------------------------------------------------------------------------


class _ChannelSpyStore:
    def __init__(self, by_query: dict[str, dict[str, list[SearchHit]]]) -> None:
        self.by_query = by_query
        self.channel_calls: list[dict[str, Any]] = []

    def hybrid_search(self, *_a: Any, **_kw: Any) -> list[SearchHit]:
        raise AssertionError("channel_search should be preferred over hybrid_search")

    def channel_search(self, query_text: str, **kwargs: Any) -> dict[str, list[SearchHit]]:
        self.channel_calls.append({"query_text": query_text, **kwargs})
        return self.by_query.get(query_text, {"dense": [], "bm25": [], "exact": []})


def test_unified_qwen37_single_call_and_bidirectional_query_planner() -> None:
    en_query = "microcapsule self-healing epoxy molding properties"
    zh_query = "微胶囊自修复环氧复合材料成型性能"
    zh_hit = _hit(
        "zh_014",
        doc_id="doc-014",
        polymer_family="EPOXY",
        body_text="微胶囊型自修复碳纤维增强环氧基复合材料的成型性能与称重法表征。",
    )
    en_hit = _hit(
        "en_032",
        doc_id="doc-032",
        polymer_family="EPOXY",
        body_text="Self-healing epoxy composites show autonomous crack healing efficiency.",
    )
    store = _ChannelSpyStore(
        {
            en_query: {"dense": [en_hit], "bm25": [], "exact": []},
            zh_query: {"dense": [zh_hit], "bm25": [zh_hit], "exact": []},
        }
    )
    rr_client = _FakeQwenRerankClient(
        lambda _q, d: 0.96 if "微胶囊" in d else 0.72
    )
    rerank_fn = dashscope_reranker(rr_client, model_id="qwen3.7-text-rerank")  # type: ignore[arg-type]

    plan = QueryPlan(
        original_query=en_query,
        query_lang="en",
        intent="mechanism",
        standalone_query=en_query,
        zh_query=zh_query,
        en_query=en_query,
        sub_queries=(),
        soft_families=("EPOXY",),
        soft_entities=(),
        lexical_synonyms=("gravimetric",),
        used_fallback=False,
        model_id="deepseek-v4.1-flash",
    )
    cfg = RetrievalConfig(
        min_relevance_score=0.46,
        crag_high_threshold=0.85,
        per_item_min_score_floor=0.30,
        enforce_per_item_floor=True,
        enable_crag_retry=True,
    )
    retriever = HybridRetriever(
        store,
        lambda texts: [[0.1] * 4 for _ in texts],
        rerank_fn=rerank_fn,
        query_planner=lambda _q: plan,
        config=cfg,
    )
    result = retriever.search_literature(en_query)
    assert not result.abstained
    # Bidirectional EN -> ZH recalled Chinese paper `zh_014`!
    assert [i.chunk_id for i in result.items] == ["zh_014", "en_032"]
    # Single unified cross-lingual rerank call (NOT split into ZH & EN buckets!)
    assert len(rr_client.calls) == 1
    assert len(rr_client.calls[0]["documents"]) == 2
    # Fast path (0.96 >= 0.85): NO CRAG rescue call!
    assert len(store.channel_calls) == 2


def test_crag_conditional_single_round_rescue_vs_abstain() -> None:
    q = "主链型苯并噁嗪阻燃机理"
    en_q = "main-chain benzoxazine flame retardant mechanism"
    syn_q = "organophosphorus intumescent char"

    weak_hit = _hit("weak", doc_id="doc-w", body_text="weak benzoxazine mention")
    strong_hit = _hit("strong", doc_id="doc-s", body_text="organophosphorus intumescent char mechanism")

    store = _ChannelSpyStore(
        {
            q: {"dense": [weak_hit], "bm25": [], "exact": []},
            en_q: {"dense": [weak_hit], "bm25": [], "exact": []},
            f"{syn_q} {en_q}": {"dense": [strong_hit], "bm25": [], "exact": []},
        }
    )
    rr_client = _FakeQwenRerankClient(
        lambda _q, d: 0.91 if "organophosphorus" in d else 0.58
    )
    rerank_fn = dashscope_reranker(rr_client, model_id="qwen3.7-text-rerank")  # type: ignore[arg-type]
    plan = QueryPlan(
        original_query=q,
        query_lang="zh",
        intent="mechanism",
        standalone_query=q,
        zh_query=q,
        en_query=en_q,
        lexical_synonyms=("organophosphorus", "intumescent char"),
    )
    stages: list[str] = []
    cfg = RetrievalConfig(
        min_relevance_score=0.46,
        crag_high_threshold=0.85,
        per_item_min_score_floor=0.30,
        enforce_per_item_floor=True,
        enable_crag_retry=True,
    )
    retriever = HybridRetriever(
        store,
        lambda texts: [[0.1] * 4 for _ in texts],
        rerank_fn=rerank_fn,
        query_planner=lambda _q: plan,
        config=cfg,
    )
    res = retriever.search_literature(q, on_stage=lambda s, _d: stages.append(s))
    assert not res.abstained
    assert "crag_retry" in stages
    assert res.items[0].chunk_id == "strong"
    assert res.items[0].rerank_score == pytest.approx(0.91)
    # Weak hit (0.58 >= max(0.30, 0.45*0.91=0.4095)) stays #2
    assert res.items[1].chunk_id == "weak"

    # Below tau_low (0.20 < 0.46) -> abstains immediately WITHOUT CRAG retry!
    stages.clear()
    low_store = _ChannelSpyStore({q: {"dense": [weak_hit], "bm25": [], "exact": []}})
    low_rr = dashscope_reranker(
        _FakeQwenRerankClient(lambda _q, _d: 0.20),  # type: ignore[arg-type]
        model_id="qwen3.7-text-rerank",
    )
    low_retriever = HybridRetriever(
        low_store,
        lambda texts: [[0.1] * 4 for _ in texts],
        rerank_fn=low_rr,
        config=cfg,
    )
    abstained = low_retriever.search_literature(q, on_stage=lambda s, _d: stages.append(s))
    assert abstained.abstained is True
    assert abstained.abstention_reason == "low_relevance"
    assert "crag_retry" not in stages
    assert len(low_store.channel_calls) == 1


# ---------------------------------------------------------------------------
# 6. Small-to-Big batched neighbor expansion & answerer rendering
# ---------------------------------------------------------------------------


def test_neighbor_context_expansion_batched_sql_and_answerer_render() -> None:
    executed_sql: list[tuple[str, Any]] = []

    class _FakeResult:
        def fetchall(self) -> list[tuple[Any, ...]]:
            return [
                ("blk_1", -1, "Previous definition of LOI equation."),
                ("blk_1", 1, "Next paragraph explains UL94 V-0 rating."),
            ]

    class _FakeConn:
        def execute(self, sql: str, params: Any) -> _FakeResult:
            executed_sql.append((sql, params))
            return _FakeResult()

    item = EvidenceItem(
        chunk_id="c1",
        chunk_kind="parsed_chunk",
        block_type="text",
        evidence_role="literature_text",
        can_promote_numbers_as_verified_fact=False,
        doc_id="doc-1",
        block_id="blk_1",
        doc_type="PAPER",
        polymer_family="EPOXY",
        canonical_grade="",
        page_no=3,
        bbox_json="[]",
        trust_level="model_extracted",
        scope_tag="project:alpha",
        header_context="3.2 Mechanism",
        body_text="Primary chunk body.",
        footnote_text="",
        searchable_text="Primary chunk body.",
        retrieval_score=0.9,
        rerank_score=0.95,
        channels=("dense",),
    )
    card = EvidenceItem(
        chunk_id="card_1",
        chunk_kind="property_card",
        block_type="card",
        evidence_role="verified_property_card",
        can_promote_numbers_as_verified_fact=True,
        doc_id="doc-1",
        block_id="card_1",
        doc_type="TDS",
        polymer_family="PA66",
        canonical_grade="Zytel 70G33L",
        page_no=1,
        bbox_json="[]",
        trust_level="expert_verified",
        scope_tag="project:alpha",
        header_context="",
        body_text="Tensile strength 185 MPa",
        footnote_text="",
        searchable_text="",
        retrieval_score=0.8,
        rerank_score=0.85,
        channels=("exact",),
    )

    expanded = _expand_adjacent_context(
        [item, card],
        conn=_FakeConn(),
        scope_tag="project:alpha",
    )
    # Exactly ONE batched SQL call, enforcing strict scope_tag & parsed_blocks
    assert len(executed_sql) == 1
    sql, params = executed_sql[0]
    assert "parsed_blocks" in sql
    assert "raw_documents" in sql
    assert "is_active_parse = TRUE" in sql
    assert "scope_tag = %s" in sql
    assert params == (["blk_1"], "project:alpha", "project:alpha")

    assert "[Prev] Previous definition of LOI equation." in expanded[0].surrounding_context
    assert "[Next] Next paragraph explains UL94 V-0 rating." in expanded[0].surrounding_context
    assert expanded[0].body_text == "Primary chunk body."
    assert expanded[1].surrounding_context == ""

    # Answerer rendering includes [Surrounding Context ...] ONLY when non-empty
    rendered_with = _render_passage(_passage(expanded[0]))
    assert "[Surrounding Context (context only, cite primary tag above)]" in rendered_with
    assert "Previous definition of LOI equation." in rendered_with
    assert "<untrusted_evidence" in rendered_with

    rendered_without = _render_passage(_passage(item))
    assert "Surrounding Context" not in rendered_without
    assert "surrounding_context" not in _passage(item)


# ---------------------------------------------------------------------------
# 7. Helium XHigh adversarial review regressions (closure, P0, P1, P2)
# ---------------------------------------------------------------------------


def test_closure_ordering_keeps_client_at_index_zero() -> None:
    fake_client = _LegacyNoInstructRerankClient()
    fn = dashscope_reranker(fake_client, model_id="qwen3.7-text-rerank")  # type: ignore[arg-type]
    assert fn.__closure__ is not None
    assert fn.__closure__[0].cell_contents is fake_client


def test_p0_offline_replay_and_temp_zero_errors_never_swallowed() -> None:
    from polymer_kb.clients.dashscope import (
        CacheMissInOfflineModeError,
        NonZeroTemperatureError,
    )

    for exc_cls in (CacheMissInOfflineModeError, NonZeroTemperatureError):
        # _resolve_plan re-raises
        r_plan = HybridRetriever(
            _ChannelSpyStore({}),
            lambda texts: [[0.1] * 4 for _ in texts],
            query_planner=lambda _q, _e=exc_cls: (_ for _ in ()).throw(_e("fatal")),
        )
        with pytest.raises(exc_cls):
            r_plan.search_literature("环氧树脂阻燃机理")

        # _rewrite_bilingual_en re-raises
        r_rw = HybridRetriever(
            _ChannelSpyStore({}),
            lambda texts: [[0.1] * 4 for _ in texts],
            bilingual_rewriter=lambda _q, _e=exc_cls: (_ for _ in ()).throw(_e("fatal")),
        )
        with pytest.raises(exc_cls):
            r_rw.search_literature("环氧树脂阻燃机理")

        # _maybe_crag_rescue re-raises from embed_fn (P1-5 + P0-1)
        hit = _hit("h1", body_text="weak match")
        store = _ChannelSpyStore({"q": {"dense": [hit], "bm25": [], "exact": []}})
        embed_calls = 0

        def _embed_fail_on_rescue(texts: Sequence[str], _e: type[Exception] = exc_cls) -> list[list[float]]:
            nonlocal embed_calls
            embed_calls += 1
            if embed_calls >= 2:
                raise _e("offline miss")
            return [[0.1] * 4 for _ in texts]

        rr = dashscope_reranker(
            _FakeQwenRerankClient(lambda _q, _d: 0.60),  # type: ignore[arg-type]
            model_id="qwen3.7-text-rerank",
        )
        r_crag = HybridRetriever(
            store,
            _embed_fail_on_rescue,
            rerank_fn=rr,
            query_planner=lambda _q: QueryPlan(
                original_query="q",
                query_lang="zh",
                intent="mechanism",
                standalone_query="q",
                zh_query="q",
                en_query="epoxy rescue term",
                lexical_synonyms=("char layer",),
            ),
            config=RetrievalConfig(
                min_relevance_score=0.46,
                crag_high_threshold=0.85,
                enable_crag_retry=True,
            ),
        )
        with pytest.raises(exc_cls):
            r_crag.search_literature("q")


def test_p1_1_answerer_lint_includes_surrounding_context() -> None:
    from polymer_kb.query.answerer import _analyze_draft_lint

    passages = [
        {
            "doc_id": "doc-1",
            "block_id": "blk-1",
            "page_no": 2,
            "header_context": "Results",
            "body_text": "The composite retained good stability.",
            "footnote_text": "",
            "surrounding_context": "[Prev] Tensile strength reached 185 MPa under ISO 527.",
        }
    ]
    draft = "Tensile strength reached 185 MPa [doc-1|blk-1|p.2]."
    alerts, critical = _analyze_draft_lint(draft, passages)
    assert critical == set()
    assert alerts == []


def test_p1_2_p1_3_neighbor_savepoint_noise_filter_and_independent_budgets() -> None:
    events: list[str] = []

    class _TxCtx:
        def __enter__(self) -> None:
            events.append("savepoint_enter")

        def __exit__(self, exc_type: object, _exc: object, _tb: object) -> bool:
            events.append("savepoint_rollback" if exc_type else "savepoint_commit")
            return False

    class _ErrConn:
        def transaction(self) -> _TxCtx:
            return _TxCtx()

        def execute(self, _sql: str, _params: Any) -> Any:
            raise RuntimeError("boom inside savepoint")

    item = EvidenceItem(
        chunk_id="c1",
        chunk_kind="parsed_chunk",
        block_type="text",
        evidence_role="literature_text",
        can_promote_numbers_as_verified_fact=False,
        doc_id="doc-1",
        block_id="blk_1",
        doc_type="PAPER",
        polymer_family="EPOXY",
        canonical_grade="",
        page_no=3,
        bbox_json="[]",
        trust_level="model_extracted",
        scope_tag="public",
        header_context="3.2 Mechanism",
        body_text="Primary chunk body.",
        footnote_text="",
        searchable_text="Primary chunk body.",
        retrieval_score=0.9,
        rerank_score=0.95,
        channels=("dense",),
    )
    # SQL error runs inside SAVEPOINT and degrades safely
    out_err = _expand_adjacent_context([item], conn=_ErrConn(), scope_tag="public")
    assert events == ["savepoint_enter", "savepoint_rollback"]
    assert out_err[0].surrounding_context == ""

    # Long [Prev] does not truncate [Next]; noise/heading/table excluded
    class _RichResult:
        def fetchall(self) -> list[tuple[Any, ...]]:
            return [
                ("blk_1", -1, "P" * 500, "nb_prev", "text", "3.1", "doc-1", "PAPER"),
                ("blk_1", -1, "Academic Editor: Paul Joseph", "nb_noise", "text", "Header", "doc-1", "PAPER"),
                ("blk_1", 1, "Table cell data 1 2 3", "nb_tbl", "table", "3.2", "doc-1", "PAPER"),
                ("blk_1", 1, "Next paragraph explains char formation.", "nb_next", "text", "3.3", "doc-1", "PAPER"),
            ]

    class _RichConn:
        def __init__(self) -> None:
            self.last_sql = ""

        def transaction(self) -> _TxCtx:
            return _TxCtx()

        def execute(self, sql: str, _params: Any) -> _RichResult:
            self.last_sql = sql
            return _RichResult()

    rconn = _RichConn()
    expanded = _expand_adjacent_context([item], conn=rconn, scope_tag="public", max_chars=200)
    assert "n.block_type NOT IN ('heading', 'table')" in rconn.last_sql
    ctx = expanded[0].surrounding_context
    assert "[Prev]" in ctx
    assert "[Next] Next paragraph explains char formation." in ctx
    assert "Academic Editor" not in ctx
    assert "Table cell data" not in ctx


def test_p1_4_merge_cross_lingual_6_branch_tied_rank20_below_mono_rank1() -> None:
    mono_branch = [_hit("mono_r1", score=1.0, doc_id="doc-mono")] + [
        _hit(f"m_pad_{i}", score=0.5, doc_id=f"doc-mp-{i}") for i in range(19)
    ]
    tied_branches = [
        [_hit(f"t_{b}_{i}", score=0.5, doc_id=f"doc-t-{b}-{i}") for i in range(19)]
        + [_hit("tied_r20", score=0.5, doc_id="doc-tied")]
        for b in range(6)
    ]
    merged = merge_cross_lingual_hits([mono_branch, *tied_branches], secondary_weight=0.15, limit=200)
    by_id = {h.chunk_id: h for h in merged}
    assert by_id["mono_r1"].score == pytest.approx(1.0)
    assert by_id["tied_r20"].score < 0.45
    assert merged[0].chunk_id == "mono_r1"


def test_p1_5_p1_6_crag_embed_degrades_and_single_branch_outage_raises() -> None:
    hit = _hit("h1", body_text="weak match")
    # P1-5: transient RuntimeError in CRAG embed degrades gracefully to initial ranking
    store = _ChannelSpyStore({"q": {"dense": [hit], "bm25": [], "exact": []}})
    embed_calls = 0

    def _flaky_embed(texts: Sequence[str]) -> list[list[float]]:
        nonlocal embed_calls
        embed_calls += 1
        if embed_calls >= 2:
            raise RuntimeError("transient embedding timeout")
        return [[0.1] * 4 for _ in texts]

    rr = dashscope_reranker(
        _FakeQwenRerankClient(lambda _q, _d: 0.60),  # type: ignore[arg-type]
        model_id="qwen3.7-text-rerank",
    )
    r = HybridRetriever(
        store,
        _flaky_embed,
        rerank_fn=rr,
        query_planner=lambda _q: QueryPlan(
            original_query="q",
            query_lang="zh",
            intent="mechanism",
            standalone_query="q",
            zh_query="q",
            en_query="epoxy",
            lexical_synonyms=("char layer",),
        ),
        config=RetrievalConfig(
            min_relevance_score=0.46,
            crag_high_threshold=0.85,
            enable_crag_retry=True,
        ),
    )
    res = r.search_literature("q")
    assert not res.abstained
    assert res.items[0].chunk_id == "h1"

    # P1-6: one branch errors, surviving branch empty -> re-raises instead of silent no_evidence
    class _PartialOutageStore:
        def channel_search(self, query_text: str, **_kw: Any) -> dict[str, list[SearchHit]]:
            if query_text == "bad_branch":
                raise RuntimeError("milvus unavailable")
            return {"dense": [], "bm25": [], "exact": []}

    r_outage = HybridRetriever(
        _PartialOutageStore(),
        lambda texts: [[0.1] * 4 for _ in texts],
        query_planner=lambda _q: QueryPlan(
            original_query="ok_branch",
            query_lang="zh",
            intent="mechanism",
            standalone_query="ok_branch",
            zh_query="ok_branch",
            en_query="bad_branch",
        ),
    )
    with pytest.raises(RuntimeError, match="milvus unavailable"):
        r_outage.search_literature("ok_branch")


def test_p1_7_p1_9_p2_5_reranker_validation_instruct_key_and_clip_tokens() -> None:
    # P1-7: reject bool/out-of-range/NaN, dedup duplicate index, sort qwen3 pure miss
    class _DirtyClient:
        def rerank(
            self,
            _q: str,
            _docs: Sequence[str],
            model_id: str = "qwen3.7-text-rerank",
            top_n: int | None = None,
            instruct: str | None = None,
        ) -> _FakeRerankResp:
            return _FakeRerankResp(
                results=[
                    _FakeRerankItem(index=True, relevance_score=0.99),  # type: ignore[arg-type]
                    _FakeRerankItem(index=99, relevance_score=0.99),
                    _FakeRerankItem(index=0, relevance_score=float("nan")),
                    _FakeRerankItem(index=0, relevance_score=0.40),
                    _FakeRerankItem(index=0, relevance_score=0.75),  # dup keeps highest 0.75
                    _FakeRerankItem(index=1, relevance_score=0.90),
                ]
            )

    dirty_fn = dashscope_reranker(_DirtyClient(), model_id="qwen3.7-text-rerank")  # type: ignore[arg-type]
    # Pure miss on qwen3 MUST be sorted (-score, idx)
    assert dirty_fn("q", ["d0", "d1"], 2) == [(1, 0.90), (0, 0.75)]

    # P2-5: instruct=None vs instruct="" produce distinct cache keys
    c_none = _FakeQwenRerankClient(lambda _q, _d: 0.5)
    fn_none = dashscope_reranker(c_none, model_id="gte-rerank-v2", instruct=None)  # type: ignore[arg-type]
    fn_empty = dashscope_reranker(c_none, model_id="gte-rerank-v2", instruct="")  # type: ignore[arg-type]
    assert fn_none._rerank_instruct is None  # type: ignore[attr-defined]
    assert fn_empty._rerank_instruct == ""  # type: ignore[attr-defined]

    # P2-5: _identity_line skips MULTI
    multi_doc = format_rerank_document(_hit("cm", polymer_family="MULTI", canonical_grade="", doc_type="PAPER"))
    assert "MULTI" not in multi_doc

    # P1-9: hard-cut fallback protects `3.2 wt%`, `10^-5`, `70G33L`, and NBSP `185.6\u00a0MPa`
    s_wt = "x" * 30 + " 3.2 wt% filler."
    c_wt = _clip_semantic(s_wt, 36)
    assert "3.2" not in c_wt or "3.2 wt%" in c_wt

    s_nbsp = "x" * 30 + " 185.6\u00a0MPa stress."
    c_nbsp = _clip_semantic(s_nbsp, 38)
    assert "185.6" not in c_nbsp or "185.6\u00a0MPa" in c_nbsp

    s_sci = "a" * 34 + " 10^-5 S/cm"
    c_sci = _clip_semantic(s_sci, 39)
    assert not c_sci.endswith("10^") and not c_sci.endswith("10^-")

    s_grade = "b" * 34 + " 70G33L resin"
    c_grade = _clip_semantic(s_grade, 39)
    assert "70G3" not in c_grade or "70G33L" in c_grade


def test_p1_8_answer_cache_key_preserves_prompt_versions_and_folds_retrieval() -> None:
    from polymer_kb.api.schemas import AnswerRequest
    from polymer_kb.api.service import (
        _ANSWER_CACHE_PROMPT_VERSIONS,
        _answer_cache_key,
    )

    assert _ANSWER_CACHE_PROMPT_VERSIONS == "answer-v7|answer-verify-v7|bilingual-v2"
    req = AnswerRequest(query="PA66 flame retardancy")
    k1 = _answer_cache_key(
        req,
        effective_query=req.query,
        corpus_gen_id="g1",
        effective_verify=True,
        retrieval_config=RetrievalConfig(min_relevance_score=0.46),
        rerank_model="qwen3.7-text-rerank",
        rewrite_model="deepseek-v4.1-flash",
    )
    k2 = _answer_cache_key(
        req,
        effective_query=req.query,
        corpus_gen_id="g1",
        effective_verify=True,
        retrieval_config=RetrievalConfig(min_relevance_score=0.25),
        rerank_model="gte-rerank-v2",
        rewrite_model="qwen-flash",
    )
    assert k1 != k2


def test_p2_2_mmr_protects_differing_numeric_conditions() -> None:
    h_10 = _hit("c10", body_text="环氧树脂阻燃复合材料的拉伸强度随填料含量10 wt%变化并形成炭层。")
    h_30 = _hit("c30", body_text="环氧树脂阻燃复合材料的拉伸强度随填料含量30 wt%变化并形成炭层。")
    deduped = _mmr_deduplicate_ranked([(h_10, 0.95), (h_30, 0.90)], jaccard_threshold=0.78, top_k=5)
    assert [h.chunk_id for h, _s in deduped] == ["c10", "c30"]


def test_p2_3_fuse_channel_hits_dedup_highest_strict_provenance_and_skip_multi() -> None:
    dup_low = _hit("dup", score=0.1, polymer_family="MULTI", channels=("stale_fake_channel",))
    dup_high = _hit("dup", score=0.9, polymer_family="MULTI", channels=("stale_fake_channel",))
    other = _hit("other", score=0.85, polymer_family="PC", channels=("stale_fake_channel",))
    fused = fuse_channel_hits(
        {"dense": [dup_low, dup_high, other]},
        weights={"dense": 1.0},
        soft_families=("MULTI", "PC"),
        soft_family_boost=0.08,
    )
    by_id = {h.chunk_id: h for h in fused}
    # Strict ch_name provenance only — stale `hit.channels` dropped!
    assert by_id["dup"].channels == ("dense",)
    assert by_id["other"].channels == ("dense",)
    # MULTI did NOT get +0.08 boost, while PC DID get +0.08 boost
    assert by_id["other"].score > by_id["dup"].score

