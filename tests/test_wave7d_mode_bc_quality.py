"""Offline tests for Wave 7D Track 3 (Mode B/C retrieval & answer quality)."""

from __future__ import annotations

import inspect
from collections.abc import Sequence
from typing import Any

import pytest

from polymer_kb.query.answerer import (
    _DIFF_VERIFIER_SYSTEM_PROMPT,
    _SYSTEM_PROMPT,
    apply_verification_diff,
    dashscope_answer_synthesizer,
    dashscope_answer_verifier,
    segment_draft_for_verification,
    synthesize_grounded_answer,
)
from polymer_kb.query.models import (
    CellCitation,
    ConditionBucketGroup,
    ConditionEcho,
    GatedPropertyFact,
    GatedQueryResult,
    MultiPropertyFilterQuery,
    PropertyPredicate,
)
from polymer_kb.query.retriever import (
    HybridRetriever,
    RetrievalConfig,
    extract_mechanism_subquery,
)
from polymer_kb.sync.filter_builder import RetrievalFilter
from polymer_kb.sync.milvus_store import SearchHit


def _hit(**overrides: Any) -> SearchHit:
    data: dict[str, Any] = {
        "chunk_id": "blk-lit-1",
        "score": 0.85,
        "chunk_kind": "parsed_chunk",
        "block_type": "text",
        "doc_id": "doc-lit-1",
        "block_id": "blk-lit-1",
        "doc_type": "PAPER",
        "polymer_family": "PA66",
        "canonical_grade": "",
        "page_no": 4,
        "bbox_json": "[]",
        "trust_level": "model_extracted",
        "is_searchable": True,
        "scope_tag": "public",
        "header_context": "Glass fiber reinforcement",
        "body_text": "Glass fiber carries applied load across the PA66 matrix interface.",
        "footnote_text": "",
        "searchable_text": "Glass fiber carries applied load across the PA66 matrix interface.",
        "exact_tokens": "",
        "channels": ("dense", "bm25"),
    }
    data.update(overrides)
    return SearchHit(**data)


def _gated_result() -> GatedQueryResult:
    conditions = ConditionEcho(condition_state="dry")
    fact = GatedPropertyFact(
        prop_id="prop-1",
        doc_id="doc-tds-1",
        doc_revision="v1",
        block_id="blk-tds-1",
        grade_id="grade-1",
        canonical_grade="Zytel 70G33L",
        polymer_family="PA66",
        property_category="mechanical",
        property_name_std="tensile_strength",
        value_role="typical",
        raw_value_str="185",
        raw_unit="MPa",
        value_relation="eq",
        si_lower=185.0,
        si_lower_inclusive=True,
        si_upper=185.0,
        si_upper_inclusive=True,
        is_approximate=False,
        si_unit="MPa",
        trust_level="expert_verified",
        review_status="approved",
        scope_tag="public",
        match_certainty="strict_guaranteed",
        predicate_idx=0,
        conditions=conditions,
        citation=CellCitation(doc_id="doc-tds-1", block_id="blk-tds-1", evidence_page=1),
    )
    return GatedQueryResult(
        abstained=False,
        abstention_reason=None,
        allow_cross_doc_join=False,
        cross_document_synthesis_warning=False,
        multi_source_values=False,
        multi_condition_bucket_warning=False,
        rows=[fact],
        allowed_block_ids=[fact.block_id],
        buckets=[
            ConditionBucketGroup(
                grade_id=fact.grade_id,
                canonical_grade=fact.canonical_grade,
                property_name_std=fact.property_name_std,
                value_role_bucket="typical",
                conditions=conditions,
                facts=[fact],
                multi_source_values=False,
            )
        ],
    )


class _SpyIndex:
    def __init__(self, hits: Sequence[SearchHit]) -> None:
        self.hits = list(hits)
        self.calls: list[dict[str, Any]] = []

    def hybrid_search(self, query_text: str, **kwargs: Any) -> list[SearchHit]:
        self.calls.append({"query_text": query_text, **kwargs})
        filt = kwargs.get("retrieval_filter")
        chosen = list(self.hits)
        if isinstance(filt, RetrievalFilter) and filt.chunk_kinds is not None:
            allowed_kinds = set(filt.chunk_kinds)
            chosen = [hit for hit in chosen if hit.chunk_kind in allowed_kinds]
        top_k = int(kwargs.get("top_k") or len(chosen) or 1)
        return chosen[:top_k]


def _pa66_structured_query() -> MultiPropertyFilterQuery:
    return MultiPropertyFilterQuery(
        polymer_family="PA66",
        predicates=[
            PropertyPredicate(
                property_name_std="tensile_strength",
                comparator="gte",
                value_si=150.0,
            )
        ],
    )


@pytest.mark.parametrize(
    ("query_text", "expected"),
    [
        (
            "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号，并解释为什么玻纤增强能提高拉伸强度？",
            "PA66 为什么玻纤增强能提高拉伸强度？",
        ),
        (
            "筛选干态拉伸强度 >= 150 MPa 的 PA66 牌号，并解释上浆剂如何改善纤维增强复合材料的界面？",
            "PA66 上浆剂如何改善纤维增强复合材料的界面？",
        ),
        (
            "Filter PA66 grades with dry tensile strength >= 150 MPa and explain how fiber sizing or reinforcement improves composite mechanical performance.",
            "PA66 how fiber sizing or reinforcement improves composite mechanical performance",
        ),
        (
            "Zytel 70G33L 的干态拉伸强度是多少？为什么玻纤增强会影响聚酰胺的力学性能？",
            "为什么玻纤增强会影响聚酰胺的力学性能？",
        ),
        (
            "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号，并解释玻纤增强机理",
            "PA66 玻纤增强机理",
        ),
        (
            "筛选干态拉伸强度 >= 150 MPa 的 PA66 牌号，并解释 PA66 玻纤增强界面机理",
            "PA66 玻纤增强界面机理",
        ),
        (
            "Filter PA66 grades with dry tensile strength >= 150 MPa and explain why glass fiber increases strength?",
            "PA66 why glass fiber increases strength?",
        ),
        (
            "为什么玻纤增强能提高 PA66 的拉伸强度？",
            "为什么玻纤增强能提高 PA66 的拉伸强度？",
        ),
        (
            "Zytel 70G33L 干态拉伸强度 >= 150 MPa 吗，为什么？",
            "Zytel 70G33L 干态拉伸强度 >= 150 MPa 吗，为什么？",
        ),
        (
            "筛选干态拉伸强度 >= 150 MPa 的 PA66 牌号，并解释 PETG 和 PPS 的增韧机理？",
            "PETG 和 PPS 的增韧机理？",
        ),
        (
            "为什么在 120 °C 退火会提高 PLA 结晶度，并解释为什么熔点略升？",
            "为什么在 120 °C 退火会提高 PLA 结晶度，并解释为什么熔点略升？",
        ),
        (
            "Explain how fiber sizing works, and discuss why PA66 absorbs moisture.",
            "Explain how fiber sizing works, and discuss why PA66 absorbs moisture.",
        ),
        (
            "Filter PA66 grades >= 150 MPa and explain fiber orientation, etc.",
            "PA66 fiber orientation, etc.",
        ),
    ],
)
def test_extract_mechanism_subquery_patterns(query_text: str, expected: str) -> None:
    assert extract_mechanism_subquery(query_text) == expected


def test_mode_c_excludes_property_cards_uses_subquery_and_verifies_citations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "polymer_kb.query.retriever.execute_pg_gate",
        lambda *_a, **_kw: _gated_result(),
    )
    card_hit = _hit(
        chunk_id="card_grade_zytel_70g33l",
        block_id="",
        chunk_kind="property_card",
        block_type="card",
        doc_id="doc-tds-1",
        page_no=1,
        trust_level="expert_verified",
        body_text="Zytel 70G33L dry tensile strength 185 MPa.",
        searchable_text="Zytel 70G33L dry tensile strength 185 MPa.",
    )
    lit_hit = _hit(
        chunk_id="blk-lit-42",
        block_id="blk-lit-42",
        doc_id="doc-paper-7",
        page_no=6,
    )
    store = _SpyIndex([card_hit, lit_hit])
    rerank_queries: list[str] = []

    def rerank(query: str, documents: Sequence[str], _top_n: int | None) -> list[tuple[int, float]]:
        rerank_queries.append(query)
        return [(idx, 0.92 - idx * 0.1) for idx in range(len(documents))]

    retriever = HybridRetriever(
        store,
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=rerank,
        config=RetrievalConfig(
            include_property_cards=True,
            fetch_mode_a_supplementary_context=False,
        ),
    )
    original_query = (
        "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号，并解释为什么玻纤增强能提高拉伸强度？"
    )
    events: list[tuple[str, dict[str, Any]]] = []
    response = retriever.query(
        original_query,
        structured_query=_pa66_structured_query(),
        on_stage=lambda s, d: events.append((s, d)),
    )

    assert response.route.mode == "C"
    assert response.query == original_query
    assert store.calls[0]["query_text"] == "PA66 为什么玻纤增强能提高拉伸强度？"
    assert store.calls[0]["retrieval_filter"].chunk_kinds == ("parsed_chunk",)
    assert rerank_queries == ["PA66 为什么玻纤增强能提高拉伸强度？"]
    assert len(response.mechanism_context) == 1
    assert response.mechanism_context[0].chunk_kind == "parsed_chunk"
    assert response.mechanism_context[0].block_id == "blk-lit-42"
    assert not any(
        item.chunk_kind == "property_card" or item.chunk_id.startswith("card_grade_")
        for item in response.mechanism_context
    )

    answer = synthesize_grounded_answer(
        response,
        synthesize_fn=lambda _q, _p: "玻纤通过界面传递载荷提高拉伸强度 [doc-paper-7|blk-lit-42|p.6]。",
        verify_fn=lambda _q, _p, draft: draft,
        on_stage=lambda s, d: events.append((s, d)),
    )
    assert not answer.abstained
    mech_citations = [c for c in answer.citations if c.evidence_role != "gated_structured_fact"]
    assert len(mech_citations) == 1
    assert mech_citations[0].verified is True
    assert mech_citations[0].evidence_role == "literature_text"
    assert mech_citations[0].block_id == "blk-lit-42"
    assert [s for s, _ in events] == [
        "routing",
        "retrieving",
        "reranking",
        "synthesizing",
        "verifying",
    ]


def test_mode_c_falls_back_to_full_query_when_subquery_abstains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "polymer_kb.query.retriever.execute_pg_gate",
        lambda *_a, **_kw: _gated_result(),
    )
    lit_hit = _hit(chunk_id="blk-fallback", block_id="blk-fallback", doc_id="doc-fb", page_no=3)
    store = _SpyIndex([lit_hit])
    rerank_queries: list[str] = []

    def rerank(query: str, documents: Sequence[str], _top_n: int | None) -> list[tuple[int, float]]:
        rerank_queries.append(query)
        score = 0.88 if query.startswith("Filter ") else 0.12
        return [(idx, score) for idx in range(len(documents))]

    retriever = HybridRetriever(
        store,
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=rerank,
        config=RetrievalConfig(
            include_property_cards=True,
            fetch_mode_a_supplementary_context=False,
        ),
    )
    original_query = (
        "Filter PA66 grades with dry tensile strength >= 150 MPa and "
        "explain how fiber sizing or reinforcement improves composite mechanical performance."
    )
    events: list[str] = []
    response = retriever.query(
        original_query,
        structured_query=_pa66_structured_query(),
        on_stage=lambda stage, _detail: events.append(stage),
    )

    assert response.route.mode == "C"
    assert response.query == original_query
    assert rerank_queries == [
        "PA66 how fiber sizing or reinforcement improves composite mechanical performance",
        "how fiber sizing or reinforcement improves composite mechanical performance",
        original_query,
    ]
    assert [call["retrieval_filter"].chunk_kinds for call in store.calls] == [
        ("parsed_chunk",),
        ("parsed_chunk",),
        ("parsed_chunk",),
    ]
    assert [item.block_id for item in response.mechanism_context] == ["blk-fallback"]
    # Fallback must not emit a duplicate reranking stage event.
    assert events == ["routing", "retrieving", "reranking"]


def test_mode_c_three_tier_fallback_prefers_raw_clause_before_full_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "polymer_kb.query.retriever.execute_pg_gate",
        lambda *_a, **_kw: _gated_result(),
    )
    lit_hit = _hit(chunk_id="blk-raw", block_id="blk-raw", doc_id="doc-raw", page_no=2)
    store = _SpyIndex([lit_hit])
    rerank_queries: list[str] = []

    def rerank(query: str, documents: Sequence[str], _top_n: int | None) -> list[tuple[int, float]]:
        rerank_queries.append(query)
        score = 0.18 if query.startswith("PA66 ") else 0.39
        return [(idx, score) for idx in range(len(documents))]

    retriever = HybridRetriever(
        store,
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=rerank,
        config=RetrievalConfig(
            include_property_cards=True,
            fetch_mode_a_supplementary_context=False,
        ),
    )
    original_query = (
        "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号，并解释为什么玻纤增强能提高拉伸强度？"
    )
    events: list[str] = []
    response = retriever.query(
        original_query,
        structured_query=_pa66_structured_query(),
        on_stage=lambda stage, _detail: events.append(stage),
    )

    assert response.query == original_query
    assert rerank_queries == [
        "PA66 为什么玻纤增强能提高拉伸强度？",
        "为什么玻纤增强能提高拉伸强度？",
    ]
    assert original_query not in rerank_queries
    assert [item.block_id for item in response.mechanism_context] == ["blk-raw"]
    assert events == ["routing", "retrieving", "reranking"]


def test_mode_c_default_supplementary_emits_reranking_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "polymer_kb.query.retriever.execute_pg_gate",
        lambda *_a, **_kw: _gated_result(),
    )
    supp_hit = _hit(chunk_id="blk-tds-1", block_id="blk-tds-1", doc_id="doc-tds-1", page_no=1)
    lit_hit = _hit(chunk_id="blk-lit-9", block_id="blk-lit-9", doc_id="doc-lit-9", page_no=4)
    store = _SpyIndex([supp_hit, lit_hit])

    retriever = HybridRetriever(
        store,
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=lambda _q, docs, _k: [(i, 0.9 - i * 0.05) for i in range(len(docs))],
        config=RetrievalConfig(include_property_cards=True),
    )
    assert retriever.config is not None
    assert retriever.config.fetch_mode_a_supplementary_context is True

    stages: list[tuple[str, dict[str, Any]]] = []
    response = retriever.query(
        "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号，并解释为什么玻纤增强能提高拉伸强度？",
        structured_query=_pa66_structured_query(),
        on_stage=lambda stage, detail: stages.append((stage, detail)),
    )
    assert response.route.mode == "C"
    assert [name for name, _ in stages].count("reranking") == 1
    assert [name for name, _ in stages] == ["routing", "retrieving", "reranking"]


def test_mode_b_still_honors_include_property_cards() -> None:
    card_hit = _hit(
        chunk_id="card_grade_1",
        block_id="",
        chunk_kind="property_card",
        block_type="card",
    )
    store = _SpyIndex([card_hit])
    retriever = HybridRetriever(
        store,
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=lambda _q, docs, _k: [(i, 0.9) for i in range(len(docs))],
        config=RetrievalConfig(include_property_cards=True),
    )
    response = retriever.query("为什么玻纤增强能提高拉伸强度？")
    assert response.route.mode == "B"
    assert store.calls[0]["retrieval_filter"].chunk_kinds == ("parsed_chunk", "property_card")


def test_answerer_v6_prompts_and_multivariable_causal_patch() -> None:
    assert (
        inspect.signature(dashscope_answer_synthesizer).parameters["prompt_version"].default
        == "answer-v7"
    )
    assert (
        inspect.signature(dashscope_answer_verifier).parameters["prompt_version"].default
        == "answer-verify-v7"
    )
    assert "NEVER combine oppositely-acting variables under a single verb" in _SYSTEM_PROMPT
    assert "intermediate or final effect" in _SYSTEM_PROMPT
    assert "parenthetical numeric examples" in _SYSTEM_PROMPT
    assert "do not contradict each other" in _SYSTEM_PROMPT
    assert "multi-variable sign conflation" in _DIFF_VERIFIER_SYSTEM_PROMPT
    assert "BOTH intermediate and final outcomes" in _DIFF_VERIFIER_SYSTEM_PROMPT
    assert "intra-sentence self-contradictions" in _DIFF_VERIFIER_SYSTEM_PROMPT
    assert "STRICT NO STYLISTIC REWRITES" in _DIFF_VERIFIER_SYSTEM_PROMPT
    assert "STRICT NO AUDIT META-COMMENTARY" in _DIFF_VERIFIER_SYSTEM_PROMPT

    draft = (
        "- 转速提高或加料量增大可提升 SME [doc-x|blk-x|p.2]；"
        "但加料量过大或转速过低会导致 SME 不足 [doc-x|blk-x|p.2]。\n"
        "- 更高温度会降低熔体黏度 [doc-y|blk-y|p.5]。"
    )
    segments = segment_draft_for_verification(draft)
    assert len(segments) == 3
    patched = apply_verification_diff(
        draft,
        segments,
        {
            "issues": ["S1: feed rate direction conflated"],
            "verdict": "patch",
            "edits": [
                {
                    "id": "S1",
                    "action": "replace",
                    "text": "减小加料量或增大转速可提高 SME [doc-x|blk-x|p.2]；",
                }
            ],
        },
    )
    assert patched == (
        "- 减小加料量或增大转速可提高 SME [doc-x|blk-x|p.2]；"
        "但加料量过大或转速过低会导致 SME 不足 [doc-x|blk-x|p.2]。\n"
        "- 更高温度会降低熔体黏度 [doc-y|blk-y|p.5]。"
    )
