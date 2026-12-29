"""Offline regression tests for GW-07 Track 7A: Mode C prompt/meta-disclaimer leak guard."""

from __future__ import annotations

import inspect
from collections.abc import Mapping, Sequence
from typing import Any

import pytest

from polymer_kb.api import service as service_mod
from polymer_kb.api.schemas import AnswerRequest
from polymer_kb.api.service import PolymerKBService
from polymer_kb.query.answerer import (
    _DIFF_VERIFIER_SYSTEM_PROMPT,
    _SYSTEM_PROMPT,
    ABSTAIN_TEXT,
    _strip_meta_disclaimer_lines,
    dashscope_answer_stream_synthesizer,
    dashscope_answer_synthesizer,
    dashscope_answer_verifier,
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
    EvidenceItem,
    HybridRetriever,
    QueryResponse,
    RetrievalConfig,
    extract_mechanism_subquery,
)
from polymer_kb.query.router import RouteDecision
from polymer_kb.sync.filter_builder import RetrievalFilter
from polymer_kb.sync.milvus_store import SearchHit

_COMPOUND_QUERY = "筛选热变形温度 HDT >= 130°C 的环氧树脂牌号，并解释 CTAB 调控的机理"
_EXPECTED_MECH_QUERY = "EPOXY CTAB 调控的机理"
_RAW_MECH_CLAUSE = "CTAB 调控的机理"


def _hit(**overrides: Any) -> SearchHit:
    data: dict[str, Any] = {
        "chunk_id": "blk_2",
        "score": 0.88,
        "chunk_kind": "parsed_chunk",
        "block_type": "text",
        "doc_id": "doc_1",
        "block_id": "blk_2",
        "doc_type": "PAPER",
        "polymer_family": "EPOXY",
        "canonical_grade": "",
        "page_no": 2,
        "bbox_json": "[]",
        "trust_level": "model_extracted",
        "is_searchable": True,
        "scope_tag": "public",
        "header_context": "CTAB mechanism",
        "body_text": "CTAB 调控层间静电作用并促进纳米片分散，同时该改性体系未发生滴落。",
        "footnote_text": "",
        "searchable_text": "CTAB 调控层间静电作用并促进纳米片分散，同时该改性体系未发生滴落。",
        "exact_tokens": "",
        "channels": ("dense", "bm25"),
    }
    data.update(overrides)
    return SearchHit(**data)


def _evidence(**overrides: Any) -> EvidenceItem:
    data: dict[str, Any] = {
        "chunk_id": "blk_1",
        "chunk_kind": "parsed_chunk",
        "block_type": "text",
        "evidence_role": "literature_text",
        "can_promote_numbers_as_verified_fact": False,
        "doc_id": "doc_1",
        "block_id": "blk_1",
        "doc_type": "PAPER",
        "polymer_family": "EPOXY",
        "canonical_grade": "",
        "page_no": 1,
        "bbox_json": "[]",
        "trust_level": "model_extracted",
        "scope_tag": "public",
        "header_context": "Mechanism",
        "body_text": "CTAB regulates interlayer spacing and dispersion.",
        "footnote_text": "",
        "searchable_text": "CTAB regulates interlayer spacing and dispersion.",
        "retrieval_score": 0.85,
        "rerank_score": 0.90,
        "channels": ("dense", "bm25"),
    }
    data.update(overrides)
    return EvidenceItem(**data)


def _gated_epoxy() -> GatedQueryResult:
    cond = ConditionEcho(condition_state="dry")
    fact = GatedPropertyFact(
        prop_id="prop-hdt-1",
        doc_id="doc_tds",
        doc_revision="v1",
        block_id="blk_tds",
        grade_id="grade-ep-1",
        canonical_grade="EP-HDT-140",
        polymer_family="EPOXY",
        property_category="thermal",
        property_name_std="hdt",
        value_role="typical",
        raw_value_str="140",
        raw_unit="°C",
        value_relation="eq",
        si_lower=140.0,
        si_lower_inclusive=True,
        si_upper=140.0,
        si_upper_inclusive=True,
        is_approximate=False,
        si_unit="°C",
        trust_level="expert_verified",
        review_status="approved",
        scope_tag="public",
        match_certainty="strict_guaranteed",
        predicate_idx=0,
        conditions=cond,
        citation=CellCitation(doc_id="doc_tds", block_id="blk_tds", evidence_page=1),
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
                conditions=cond,
                facts=[fact],
                multi_source_values=False,
            )
        ],
    )


def _epoxy_structured_query() -> MultiPropertyFilterQuery:
    return MultiPropertyFilterQuery(
        polymer_family="EPOXY",
        predicates=[
            PropertyPredicate(
                property_name_std="hdt",
                comparator="gte",
                value_si=130.0,
            )
        ],
    )


def _mode_c_response(
    *,
    query: str = _COMPOUND_QUERY,
    mechanism_query: str | None = _EXPECTED_MECH_QUERY,
    items: list[EvidenceItem] | None = None,
) -> QueryResponse:
    return QueryResponse(
        query=query,
        route=RouteDecision(
            mode="C",
            triggered_mode_a=True,
            trigger_reasons=("comparator_or_range",),
            has_mechanism_intent=True,
            routing_enabled=True,
        ),
        abstained=False,
        abstention_reason=None,
        gated_structured_facts=_gated_epoxy(),
        supplementary_context=[],
        mechanism_context=list(items or [_evidence(block_id="blk_1", page_no=1), _evidence(block_id="blk_2", page_no=2)]),
        mechanism_query=mechanism_query,
    )


class _SpyIndex:
    def __init__(self, hits: Sequence[SearchHit]) -> None:
        self.hits = list(hits)
        self.calls: list[str] = []

    def hybrid_search(self, query_text: str, **kwargs: Any) -> list[SearchHit]:
        self.calls.append(query_text)
        filt = kwargs.get("retrieval_filter")
        chosen = list(self.hits)
        if isinstance(filt, RetrievalFilter) and filt.chunk_kinds is not None:
            allowed_kinds = set(filt.chunk_kinds)
            chosen = [hit for hit in chosen if hit.chunk_kind in allowed_kinds]
        top_k = int(kwargs.get("top_k") or len(chosen) or 1)
        return chosen[:top_k]


@pytest.mark.parametrize("parallel", [True, False])
def test_retriever_mode_c_sets_mechanism_query_matched_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
    parallel: bool,
) -> None:
    monkeypatch.setattr(
        "polymer_kb.query.retriever.execute_pg_gate",
        lambda *_a, **_kw: _gated_epoxy(),
    )
    expected_with_family = extract_mechanism_subquery(_COMPOUND_QUERY)
    assert expected_with_family == _EXPECTED_MECH_QUERY

    # 1. First candidate matches.
    store = _SpyIndex([_hit()])
    retriever = HybridRetriever(
        store,
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=lambda _q, docs, _k: [(i, 0.9) for i in range(len(docs))],
        config=RetrievalConfig(
            include_property_cards=True,
            fetch_mode_a_supplementary_context=not parallel,
        ),
    )
    response = retriever.query(_COMPOUND_QUERY, structured_query=_epoxy_structured_query())
    assert response.route.mode == "C"
    assert response.query == _COMPOUND_QUERY
    assert response.mechanism_query == expected_with_family
    assert set(response.as_dict().keys()) == {
        "query",
        "route",
        "abstained",
        "abstention_reason",
        "gated_structured_facts",
        "supplementary_context",
        "mechanism_context",
        "experiment_id",
        "fallback_mode",
        "analogy_suggestions",
    }

    # 2. First candidate abstains, second candidate (raw clause) matches.
    def raw_clause_rerank(query: str, docs: Sequence[str], _k: int | None) -> list[tuple[int, float]]:
        score = 0.85 if query == _RAW_MECH_CLAUSE else 0.10
        return [(i, score) for i in range(len(docs))]

    retriever_fb = HybridRetriever(
        _SpyIndex([_hit()]),
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=raw_clause_rerank,
        config=RetrievalConfig(
            include_property_cards=True,
            fetch_mode_a_supplementary_context=not parallel,
        ),
    )
    resp_fb = retriever_fb.query(_COMPOUND_QUERY, structured_query=_epoxy_structured_query())
    assert resp_fb.mechanism_query == _RAW_MECH_CLAUSE

    # 3. All candidates abstain -> defaults to mech_with_family.
    retriever_none = HybridRetriever(
        _SpyIndex([_hit()]),
        lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=lambda _q, docs, _k: [(i, 0.05) for i in range(len(docs))],
        config=RetrievalConfig(
            include_property_cards=True,
            fetch_mode_a_supplementary_context=not parallel,
        ),
    )
    resp_none = retriever_none.query(_COMPOUND_QUERY, structured_query=_epoxy_structured_query())
    assert resp_none.mechanism_context == []
    assert resp_none.mechanism_query == expected_with_family


def test_answerer_mode_c_passes_mechanism_subquery_to_synth_and_verifier() -> None:
    seen: dict[str, str] = {}

    def synth(query: str, _passages: Sequence[Mapping[str, Any]]) -> str:
        seen["synth_query"] = query
        return "- CTAB 调控层间间距 [doc_1|blk_2|p.2]。"

    def verify(query: str, _passages: Sequence[Mapping[str, Any]], draft: str) -> str:
        seen["verify_query"] = query
        return draft

    # Uses response.mechanism_query when provided.
    resp = _mode_c_response(mechanism_query="CTAB 调控的机理")
    ans = synthesize_grounded_answer(resp, synthesize_fn=synth, verify_fn=verify)
    assert not ans.abstained
    assert ans.query == _COMPOUND_QUERY
    assert seen == {
        "synth_query": "CTAB 调控的机理",
        "verify_query": "CTAB 调控的机理",
    }

    # Falls back to extract_mechanism_subquery(response.query) when mechanism_query is None.
    seen.clear()
    resp_no_mq = _mode_c_response(mechanism_query=None)
    ans_fb = synthesize_grounded_answer(resp_no_mq, synthesize_fn=synth, verify_fn=verify)
    assert not ans_fb.abstained
    assert ans_fb.query == _COMPOUND_QUERY
    assert seen == {
        "synth_query": _EXPECTED_MECH_QUERY,
        "verify_query": _EXPECTED_MECH_QUERY,
    }

    # Mode B still receives the full original query.
    seen.clear()
    resp_b = QueryResponse(
        query=_COMPOUND_QUERY,
        route=RouteDecision(
            mode="B",
            triggered_mode_a=False,
            trigger_reasons=(),
            has_mechanism_intent=True,
            routing_enabled=True,
        ),
        abstained=False,
        abstention_reason=None,
        gated_structured_facts=None,
        supplementary_context=[],
        mechanism_context=[_evidence(block_id="blk_2", page_no=2)],
    )
    synthesize_grounded_answer(resp_b, synthesize_fn=synth, verify_fn=verify)
    assert seen == {
        "synth_query": _COMPOUND_QUERY,
        "verify_query": _COMPOUND_QUERY,
    }


def test_strip_meta_disclaimer_lines_removes_screenshot_leak_and_variants() -> None:
    items = [_evidence(block_id="blk_1", page_no=1), _evidence(block_id="blk_2", page_no=2)]
    raw = (
        "Passages中未给出任何环氧树脂牌号及其热变形温度（HDT）数据 [doc_1|blk_1|p.1]\n\n"
        "- 注：原文未提及具体的牌号数值 [doc_1|blk_1|p.1]。\n"
        "- 上述文献中并未提供相关 HDT 数值 [doc_1|blk_1|p.1]。\n"
        "- The provided passages do not mention any epoxy grades or HDT values [doc_1|blk_1|p.1].\n"
        "- Note: The literature does not provide specific HDT data [doc_1|blk_1|p.1].\n"
        "- raw_table_context 中未提供具体牌号信息 [doc_1|blk_1|p.1]。\n"
        "- role=literature_text 未包含牌号数据 [doc_1|blk_1|p.1]。\n"
        "- No passage describes epoxy grades or HDT values [doc_1|blk_2|p.2].\n"
        "- 所给文献并未明确给出具体数值 [doc_1|blk_2|p.2]。\n"
        "- 上述段落未明确提及具体牌号数据 [doc_1|blk_2|p.2]。\n"
        "- **注意**：原文未提供具体数值 [doc_1|blk_2|p.2]。\n"
        "- 目前检索到的文献中没有相关牌号数据 [doc_1|blk_2|p.2]。\n"
        "- Passages 中没有 epoxy 牌号信息 [doc_1|blk_2|p.2]。\n"
        "- 本文献未提供具体数值 [doc_1|blk_2|p.2]。\n"
        "- 这些文献未提供具体牌号 [doc_1|blk_2|p.2]。\n"
        "- The passage gives no epoxy grades or HDT data [doc_1|blk_2|p.2].\n"
        "- None of the passages provide epoxy grades or HDT data [doc_1|blk_2|p.2].\n"
        "- There is no grade information in the passages [doc_1|blk_2|p.2].\n"
        "- Passages lack epoxy HDT data [doc_1|blk_2|p.2].\n"
        "- **说明**：所提供的文献中并无具体牌号或 HDT 数值 [doc_1|blk_2|p.2]。\n"
        "- **注：** 原文未提供具体牌号数值 [doc_1|blk_2|p.2]。\n"
        "- **原文未提供**任何牌号数据 [doc_1|blk_2|p.2]。\n"
        "- 文献中并无具体牌号或 HDT 数值 [doc_1|blk_2|p.2]。\n"
        "\n\n"
        "- CTAB 通过静电吸引调控层间作用并促进分散 [doc_1|blk_2|p.2]。"
    )
    cleaned = _strip_meta_disclaimer_lines(raw, items)
    assert cleaned == "- CTAB 通过静电吸引调控层间作用并促进分散 [doc_1|blk_2|p.2]。"


def test_strip_meta_disclaimer_lines_preserves_mixed_sentence_mechanisms() -> None:
    items = [_evidence(block_id="blk_2", page_no=2)]
    cases = [
        (
            "Passages中未给出具体牌号，但 CTAB 可通过静电吸引促进纳米片分散 [doc_1|blk_2|p.2]。",
            "CTAB 可通过静电吸引促进纳米片分散 [doc_1|blk_2|p.2]。",
        ),
        (
            "文献中未给出具体数值。CTAB 增大层间距并抑制团聚 [doc_1|blk_2|p.2]。",
            "CTAB 增大层间距并抑制团聚 [doc_1|blk_2|p.2]。",
        ),
        (
            "- 原文未提供 HDT 数值，然而研究表明其通过氢键交联提升耐热性 [doc_1|blk_2|p.2]。",
            "- 研究表明其通过氢键交联提升耐热性 [doc_1|blk_2|p.2]。",
        ),
        (
            "The passages do not provide grades, but CTAB increases interlayer spacing [doc_1|blk_2|p.2].",
            "CTAB increases interlayer spacing [doc_1|blk_2|p.2].",
        ),
        (
            "- **注意**：原文未提供具体数值，但 CTAB 可增强界面 [doc_1|blk_2|p.2]。",
            "- CTAB 可增强界面 [doc_1|blk_2|p.2]。",
        ),
        (
            "Passages do not mention grades, however, CTAB improves dispersion [doc_1|blk_2|p.2].",
            "CTAB improves dispersion [doc_1|blk_2|p.2].",
        ),
        (
            "The literature does not mention any flame retardant mechanism, whereas char formation blocks oxygen [doc_1|blk_2|p.2].",
            "char formation blocks oxygen [doc_1|blk_2|p.2].",
        ),
        (
            "- CTAB 可促进分散，但 Passages 中未给出具体牌号 [doc_1|blk_2|p.2]。",
            "- CTAB 可促进分散 [doc_1|blk_2|p.2]。",
        ),
        (
            "- CTAB improves dispersion. No passage describes epoxy grades [doc_1|blk_2|p.2].",
            "- CTAB improves dispersion [doc_1|blk_2|p.2].",
        ),
        (
            "- CTAB improves dispersion [doc_1|blk_2|p.2]. No passage describes epoxy grades [doc_1|blk_2|p.2].",
            "- CTAB improves dispersion [doc_1|blk_2|p.2].",
        ),
    ]
    for raw, expected in cases:
        assert _strip_meta_disclaimer_lines(raw, items) == expected


def test_strip_meta_disclaimer_lines_preserves_scientific_negatives() -> None:
    items = [_evidence(block_id="blk_2", page_no=2)]
    scientific = (
        "- 实验表明该改性体系未发生滴落 [doc_1|blk_2|p.2]。\n"
        "- 文献表明共混体系未出现滴落现象 [doc_1|blk_2|p.2]。\n"
        "- 原文指出复合材料未观察到明显相分离 [doc_1|blk_2|p.2]。\n"
        "- 材料未提供足够的交联密度导致模量降低 [doc_1|blk_2|p.2]。\n"
        "- 上述材料未包含增强纤维，因此拉伸强度较低 [doc_1|blk_2|p.2]。\n"
        "- 上述材料未涉及阻燃剂，因此燃烧时产生滴落 [doc_1|blk_2|p.2]。\n"
        "- 材料未提供阻燃保护层，导致热释放速率上升 [doc_1|blk_2|p.2]。\n"
        "- 材料未披露具体配方，但其残炭率提高 [doc_1|blk_2|p.2]。\n"
        "- 原文未报道脆性断裂，而呈韧性断裂 [doc_1|blk_2|p.2]。\n"
        "- The literature does not report thermal degradation below 300 °C [doc_1|blk_2|p.2].\n"
        "- The context does not include flame retardant, leading to dripping [doc_1|blk_2|p.2]."
    )
    assert _strip_meta_disclaimer_lines(scientific, items) == scientific


def test_extract_mechanism_subquery_chinese_comma_direct_why() -> None:
    assert (
        extract_mechanism_subquery("筛选 HDT >= 130°C 的环氧牌号，为什么 CTAB 能改善分散")
        == "EPOXY 为什么 CTAB 能改善分散"
    )
    assert (
        extract_mechanism_subquery("筛选 HDT >= 130°C 的环氧牌号，如何改善分散")
        == "EPOXY 如何改善分散"
    )


def test_strip_meta_disclaimer_lines_safety_fallback_when_all_meta() -> None:
    items = [_evidence(block_id="blk_1", page_no=1)]
    only_meta = "Passages中未给出任何环氧树脂牌号及其热变形温度（HDT）数据 [doc_1|blk_1|p.1]"
    assert _strip_meta_disclaimer_lines(only_meta, items) == only_meta

    # Unverified remaining text must not trigger stripping either.
    meta_plus_uncited = f"{only_meta}\n这是一个没有引用的普通说明。"
    assert _strip_meta_disclaimer_lines(meta_plus_uncited, items) == meta_plus_uncited

    # Standalone ABSTAIN_TEXT or blank returns None (matching _strip_trailing_abstain_disclaimer).
    assert _strip_meta_disclaimer_lines(ABSTAIN_TEXT, items) is None
    assert _strip_meta_disclaimer_lines("   ", items) is None

    # End-to-end synthesize_grounded_answer strips leak in Stage 1 before Stage 2 sees it.
    verify_seen: dict[str, str] = {}

    def verify_spy(_q: str, _p: Sequence[Mapping[str, Any]], draft: str) -> str:
        verify_seen["draft"] = draft
        return draft + "\n- The passages do not contain HDT values [doc_1|blk_1|p.1]."

    resp = _mode_c_response()
    ans = synthesize_grounded_answer(
        resp,
        synthesize_fn=lambda _q, _p: (
            "Passages中未给出任何环氧树脂牌号及其热变形温度（HDT）数据 [doc_1|blk_1|p.1]\n"
            "- CTAB 调控层间作用并促进分散 [doc_1|blk_2|p.2]。"
        ),
        verify_fn=verify_spy,
    )
    assert "Passages中未给出" not in verify_seen["draft"]
    assert not ans.abstained
    assert ans.mechanism_answer_text == "- CTAB 调控层间作用并促进分散 [doc_1|blk_2|p.2]。"
    assert "do not contain" not in (ans.mechanism_answer_text or "")

    # Only meta-disclaimer does not crash or emit empty string.
    ans_only = synthesize_grounded_answer(
        resp,
        synthesize_fn=lambda _q, _p: only_meta,
        verify_fn=None,
    )
    assert ans_only.mechanism_answer_text == only_meta


def test_prompts_and_service_cache_versions_synced_to_v7(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    synth_ver = inspect.signature(dashscope_answer_synthesizer).parameters["prompt_version"].default
    stream_ver = (
        inspect.signature(dashscope_answer_stream_synthesizer).parameters["prompt_version"].default
    )
    verify_ver = inspect.signature(dashscope_answer_verifier).parameters["prompt_version"].default
    assert synth_ver == "answer-v7"
    assert stream_ver == "answer-v7"
    assert verify_ver == "answer-verify-v7"
    assert service_mod._ANSWER_CACHE_PROMPT_VERSIONS == f"{synth_ver}|{verify_ver}|bilingual-v2"

    for term in ("Passages", "role=", "can_promote_numbers", "raw_table_context", "Draft Answer"):
        assert term in _SYSTEM_PROMPT
    assert "Passages中未给出/未提供/未提及" in _DIFF_VERIFIER_SYSTEM_PROMPT
    assert "role=" in _DIFF_VERIFIER_SYSTEM_PROMPT
    assert "can_promote_numbers" in _DIFF_VERIFIER_SYSTEM_PROMPT

    # Service passes response.mechanism_query to extract_evidence_highlights in Mode C.
    captured_hl_queries: list[str] = []

    def spy_highlights(
        items: Sequence[EvidenceItem],
        query: str,
        **_kwargs: Any,
    ) -> list[dict[str, Any]]:
        captured_hl_queries.append(query)
        return [{"doc_id": items[0].doc_id, "block_id": items[0].block_id, "page_no": items[0].page_no, "excerpt": "x"}]

    monkeypatch.setattr("polymer_kb.api.service.extract_evidence_highlights", spy_highlights)

    class _FakeRetriever:
        def query(self, _query_text: str, **_kwargs: Any) -> QueryResponse:
            return _mode_c_response(mechanism_query="CTAB 调控的机理")

    svc = PolymerKBService(
        retriever=_FakeRetriever(),  # type: ignore[arg-type]
        synthesize_fn=lambda _q, _p: "- CTAB 调控层间作用 [doc_1|blk_2|p.2]。",
    )
    svc.answer_query(AnswerRequest(query=_COMPOUND_QUERY), on_evidence=lambda _h: None)
    assert captured_hl_queries == ["CTAB 调控的机理"]
