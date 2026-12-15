"""S3-03: 3-mode router, protected reranker, and evidence-scoped retrieval.

Offline tests never open Milvus. Live tests use collection ``s303_test_chunks``
and the ``s303-`` PostgreSQL prefix. They must not drop
``polymer_knowledge_chunks`` or the two real papers.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Iterator, Sequence
from dataclasses import replace
from typing import Any

import pytest
from psycopg.types.json import Jsonb

from polymer_kb.clients.dashscope import RerankItem, RerankResponse
from polymer_kb.config import get_settings
from polymer_kb.db.connection import connect
from polymer_kb.query import (
    GatedPropertyFact,
    GatedQueryResult,
    HybridRetriever,
    MultiPropertyFilterQuery,
    PropertyPredicate,
    QueryResponse,
    RetrievalConfig,
    StructuredParseError,
    classify_evidence_role,
    format_rerank_document,
    parse_structured_query,
    rerank_hits,
    route_query,
)
from polymer_kb.query.reranker import (
    MAX_BODY_CHARS,
    MAX_FOOTNOTE_CHARS,
    MAX_HEADER_CHARS,
    dashscope_reranker,
)
from polymer_kb.sync.filter_builder import RetrievalFilter
from polymer_kb.sync.milvus_store import MilvusIndexStore, SearchHit
from polymer_kb.sync.property_card import build_parsed_chunk

_REAL_DOCS = ("doc_366c0edd881c", "doc_44f9075302d6")
_REAL_COLLECTION = "polymer_knowledge_chunks"
_COLLECTION = "s303_test_chunks"
_MECH = "为什么玻纤会提高拉伸模量、降低冲击强度？"
_MECH_LONG = "为什么玻纤增强会提高拉伸模量、降低缺口冲击强度？"
_COMPOUND = "筛选拉伸强度 >= 150 MPa 的 PA66 牌号，并解释为什么玻纤增强能提高拉伸强度？"
_UNPARSEABLE = "筛选满足 >= 150 MPa 的未知玄学指标牌号"
_UNPARSEABLE_C = "为什么未知指标 >= 150 MPa"
_DIM = 1024


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hit(**overrides: Any) -> SearchHit:
    data: dict[str, Any] = {
        "chunk_id": "chunk-1",
        "score": 0.5,
        "chunk_kind": "parsed_chunk",
        "block_type": "text",
        "doc_id": "doc-1",
        "block_id": "chunk-1",
        "doc_type": "PAPER",
        "polymer_family": "PA66",
        "canonical_grade": "",
        "page_no": 1,
        "bbox_json": "[]",
        "trust_level": "raw_fact",
        "is_searchable": True,
        "scope_tag": "public",
        "header_context": "header",
        "body_text": "body",
        "footnote_text": "footnote",
        "searchable_text": "body",
        "exact_tokens": "",
        "channels": ("dense",),
    }
    data.update(overrides)
    return SearchHit(**data)


class SpyIndex:
    """In-memory index that honors chunk id and chunk kind filters."""

    def __init__(self, hits: list[SearchHit]) -> None:
        self.hits = list(hits)
        self.calls: list[dict[str, Any]] = []

    def hybrid_search(self, query_text: str, **kwargs: Any) -> list[SearchHit]:
        self.calls.append({"query_text": query_text, **kwargs})
        filt = kwargs.get("retrieval_filter")
        chosen = list(self.hits)
        if isinstance(filt, RetrievalFilter):
            if filt.chunk_ids is not None:
                allowed = set(filt.chunk_ids)
                chosen = [hit for hit in chosen if hit.chunk_id in allowed or hit.block_id in allowed]
            if filt.chunk_kinds is not None:
                kinds = set(filt.chunk_kinds)
                chosen = [hit for hit in chosen if hit.chunk_kind in kinds]
        top_k = int(kwargs.get("top_k") or len(chosen) or 1)
        return chosen[:top_k]


class SpyEmbed:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls += 1
        return [[0.0] * (_DIM - 1) + [1.0] for _ in texts]


class SpyRerank:
    def __init__(self, score: float = 0.9) -> None:
        self.score = score
        self.calls = 0
        self.docs: list[list[str]] = []

    def __call__(
        self,
        query: str,
        documents: Sequence[str],
        top_n: int | None,
    ) -> list[tuple[int, float]]:
        self.calls += 1
        self.docs.append(list(documents))
        return [(index, self.score) for index in range(len(documents))]


def _retriever(
    hits: list[SearchHit] | None = None,
    *,
    rerank: SpyRerank | None = None,
    embed: SpyEmbed | None = None,
) -> tuple[HybridRetriever, SpyIndex, SpyEmbed]:
    store = SpyIndex([] if hits is None else hits)
    embedder = embed or SpyEmbed()
    retriever = HybridRetriever(
        store,
        embedder,
        rerank_fn=rerank,
        database_url=None,
        conn=None,
    )
    return retriever, store, embedder


def _empty_gate(query: MultiPropertyFilterQuery, **_kwargs: Any) -> GatedQueryResult:
    return GatedQueryResult(
        abstained=True,
        abstention_reason="empty_intersection",
        allow_cross_doc_join=query.allow_cross_doc_join,
        cross_document_synthesis_warning=False,
        multi_source_values=False,
        multi_condition_bucket_warning=False,
        rows=[],
        allowed_block_ids=[],
        buckets=[],
    )


def test_mechanism_questions_stay_on_mode_b() -> None:
    for text in (_MECH, _MECH_LONG, "拉伸模量", "冲击强度", "tensile modulus"):
        decision = route_query(text)
        assert decision.mode == "B"
        assert decision.triggered_mode_a is False
        assert decision.trigger_reasons == ()
        assert decision.routing_enabled is True
    assert route_query(_MECH).has_mechanism_intent is True
    assert route_query("拉伸模量").has_mechanism_intent is False


def test_bare_family_and_bare_grade_do_not_open_mode_a() -> None:
    for text in ("PA66 的拉伸模量是多少", "Zytel 70G33L", "PC", "环氧树脂"):
        decision = route_query(text)
        assert decision.mode == "B"
        assert decision.triggered_mode_a is False


def test_comparator_unit_and_grade_open_mode_a() -> None:
    comparator = route_query("拉伸强度 >= 150 MPa 的 PA66")
    assert comparator.mode == "A"
    assert "comparator_or_range" in comparator.trigger_reasons
    assert "value_with_unit_or_enum" in comparator.trigger_reasons

    flame = route_query("UL94 V-0 0.8 mm 的材料")
    assert flame.mode == "A"
    assert flame.trigger_reasons == ("value_with_unit_or_enum",)

    hdt = route_query("HDT 220℃")
    assert hdt.mode == "A"
    assert hdt.trigger_reasons == ("value_with_unit_or_enum",)

    grade = route_query("Zytel 70G33L 的拉伸模量是多少？")
    assert grade.mode == "A"
    assert grade.trigger_reasons == ("grade_filter_or_lookup",)

    screen = route_query("筛选满足阻燃要求的牌号")
    assert screen.mode == "A"
    assert screen.trigger_reasons == ("grade_filter_or_lookup",)

    english = route_query("What is the tensile strength of Makrolon 2405?")
    assert english.mode == "A"
    assert english.trigger_reasons == ("grade_filter_or_lookup",)


def test_compound_question_is_mode_c() -> None:
    decision = route_query(_COMPOUND)
    assert decision.mode == "C"
    assert decision.triggered_mode_a is True
    assert decision.has_mechanism_intent is True
    assert "comparator_or_range" in decision.trigger_reasons
    assert "grade_filter_or_lookup" in decision.trigger_reasons


def test_flame_boundaries_do_not_false_trigger() -> None:
    for text in ("REV-0", "15VA", "CHB", "habit", "phb", "BUL94"):
        decision = route_query(text)
        assert decision.mode == "B"
        assert decision.triggered_mode_a is False
        assert "value_with_unit_or_enum" not in decision.trigger_reasons


def test_e0_through_e4b_match_the_prd_matrix() -> None:
    expected = {
        "E0": (True, False, False, False, False, False),
        "E1": (True, False, False, False, False, False),
        "E2a": (True, True, False, False, False, False),
        "E2b": (True, True, True, False, False, False),
        "E3": (True, True, True, True, False, False),
        "E4a": (True, True, True, True, True, False),
        "E4b": (True, True, True, True, True, True),
    }
    for experiment_id, flags in expected.items():
        config = RetrievalConfig.for_experiment(experiment_id)  # type: ignore[arg-type]
        assert config.experiment_id == experiment_id
        assert (
            config.use_dense,
            config.use_bm25,
            config.use_exact,
            config.use_rerank,
            config.include_property_cards,
            config.enable_mode_a_routing,
        ) == flags
        assert config.rrf_k == 60
        assert config.top_k == 5
        assert config.recall_k == 20
        assert config.min_relevance_score == 0.25
    e0 = RetrievalConfig.for_experiment("E0")
    e1 = RetrievalConfig.for_experiment("E1")
    assert e0.use_dense == e1.use_dense
    assert e0.use_bm25 == e1.use_bm25
    assert e0.enable_mode_a_routing is False
    production = RetrievalConfig()
    assert production.enable_mode_a_routing is True
    assert production.use_rerank is True
    assert production.include_property_cards is True
    assert production.experiment_id is None
    with pytest.raises(ValueError, match="unknown experiment_id"):
        RetrievalConfig.for_experiment("E5")  # type: ignore[arg-type]


def test_ablation_routes_every_question_to_mode_b() -> None:
    retriever, store, _embed = _retriever([])
    questions = (
        _MECH,
        "拉伸强度 >= 150 MPa 的 PA66",
        "UL94 V-0 0.8 mm 的材料",
        "Zytel 70G33L 的拉伸模量是多少？",
        _UNPARSEABLE,
        _UNPARSEABLE_C,
        _COMPOUND,
    )
    for experiment_id in ("E0", "E1", "E2a", "E2b", "E3", "E4a"):
        config = RetrievalConfig.for_experiment(experiment_id)  # type: ignore[arg-type]
        for text in questions:
            response = retriever.query(text, config=config, alias_registry={})
            assert response.route.mode == "B"
            assert response.route.routing_enabled is False
            assert response.route.triggered_mode_a is False
            assert response.abstention_reason != "structured_parse_failed"
            assert response.gated_structured_facts is None
    assert store.calls
    structured = MultiPropertyFilterQuery(
        predicates=[PropertyPredicate(property_name_std="hdt", comparator="gt", value_si=220)]
    )
    ignored = retriever.query(
        "hello",
        structured_query=structured,
        config=RetrievalConfig.for_experiment("E0"),
        alias_registry={},
    )
    assert ignored.route.mode == "B"
    assert ignored.abstention_reason != "structured_parse_failed"
    assert ignored.gated_structured_facts is None


def test_explicit_structured_query_forces_mode_a_or_c(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("polymer_kb.query.retriever.execute_pg_gate", _empty_gate)
    structured = MultiPropertyFilterQuery(
        predicates=[
            PropertyPredicate(property_name_std="tensile_strength", comparator="gte", value_si=150)
        ]
    )
    rerank = SpyRerank()
    retriever, store, embed = _retriever([_hit()], rerank=rerank)
    forced = retriever.query("plain wording", structured_query=structured, alias_registry={})
    assert forced.route.mode == "A"
    assert forced.route.triggered_mode_a is True
    assert forced.route.trigger_reasons == ("explicit_structured_query",)
    assert forced.abstention_reason == "empty_intersection"
    mixed = retriever.query(_MECH, structured_query=structured, alias_registry={})
    assert mixed.route.mode == "C"
    assert mixed.route.triggered_mode_a is True
    assert mixed.route.has_mechanism_intent is True
    assert mixed.abstention_reason == "empty_intersection"
    assert store.calls == []
    assert embed.calls == 0
    assert rerank.calls == 0


def test_multiword_and_three_digit_grades_stay_specific() -> None:
    araldite = parse_structured_query("What is the dry tensile strength of Araldite LY 556?")
    assert araldite.grade == "Araldite LY 556"
    assert araldite.predicates[0].property_name_std == "tensile_strength"
    epon = parse_structured_query("Epon 828 的干态拉伸强度是多少？")
    assert epon.grade == "Epon 828"
    screen = parse_structured_query("筛选干态拉伸强度不低于 190 MPa 的 PA66 牌号")
    assert screen.grade is None
    assert screen.polymer_family == "PA66"
    hdt = parse_structured_query("HDT at least 220 °C")
    assert hdt.grade is None
    assert hdt.predicates[0].property_name_std == "hdt"
    assert route_query("Araldite LY 556").mode == "B"
    assert route_query("Epon 828").mode == "B"


def test_parser_grade_lookup_and_screening() -> None:
    chinese = parse_structured_query("Zytel 70G33L 的拉伸模量是多少？")
    assert chinese.grade == "Zytel 70G33L"
    assert chinese.predicates[0].property_name_std == "tensile_modulus"
    assert chinese.predicates[0].comparator is None
    assert chinese.predicates[0].value_si is None

    english = parse_structured_query("What is the tensile strength of Zytel 70G33L?")
    assert english.grade == "Zytel 70G33L"
    assert english.predicates[0].property_name_std == "tensile_strength"
    assert english.predicates[0].comparator is None

    missing = parse_structured_query("S303missing 70G33L 的拉伸模量是多少？")
    assert missing.grade == "S303missing 70G33L"
    scope = parse_structured_query("S303scope 70G33L 的拉伸模量是多少？")
    assert scope.grade == "S303scope 70G33L"
    makrolon = parse_structured_query("Makrolon 2405 的拉伸强度是多少")
    assert makrolon.grade == "Makrolon 2405"

    screen = parse_structured_query("筛选满足阻燃要求的牌号")
    assert screen.predicates[0].property_name_std == "ul94_rating"
    assert screen.predicates[0].enum_value_std is None
    assert screen.grade is None


def test_parser_comparators_ranges_units_and_conditions() -> None:
    both = parse_structured_query("筛选拉伸强度 >= 150 MPa 且 HDT > 220℃ 的 PA66 牌号")
    assert both.polymer_family == "PA66"
    assert [(item.property_name_std, item.comparator, item.value_si) for item in both.predicates] == [
        ("tensile_strength", "gte", 150.0),
        ("hdt", "gt", 220.0),
    ]

    span = parse_structured_query("tensile strength between 150 and 200 MPa")
    predicate = span.predicates[0]
    assert predicate.property_name_std == "tensile_strength"
    assert predicate.comparator == "between"
    assert predicate.value_si_min == 150.0
    assert predicate.value_si_max == 200.0

    modulus = parse_structured_query("拉伸模量 >= 10 GPa")
    assert modulus.predicates[0].property_name_std == "tensile_modulus"
    assert modulus.predicates[0].comparator == "gte"
    assert modulus.predicates[0].value_si == pytest.approx(10000)

    flame = parse_structured_query("UL94 V-0 0.8 mm 的 PC 材料")
    ul = flame.predicates[0]
    assert flame.polymer_family == "PC"
    assert ul.property_name_std == "ul94_rating"
    assert ul.enum_value_std == "V-0"
    assert ul.condition_thickness_mm == pytest.approx(0.8)
    assert ul.test_standard_family == "UL 94"

    hdt = parse_structured_query("HDT 1.8 MPa > 220℃ 干态 ISO 75").predicates[0]
    assert hdt.property_name_std == "hdt"
    assert hdt.comparator == "gt"
    assert hdt.value_si == pytest.approx(220)
    assert hdt.condition_load_mpa == pytest.approx(1.8)
    assert hdt.condition_state == "dry"
    assert hdt.test_standard_family == "ISO 75"

    mixed = parse_structured_query(
        "干态 ISO 527 拉伸强度 >= 150 MPa，厚度 0.8 mm，载荷 1.8 MPa，23°C，1 MHz"
    ).predicates[0]
    assert mixed.property_name_std == "tensile_strength"
    assert mixed.comparator == "gte"
    assert mixed.value_si == pytest.approx(150)
    assert mixed.condition_state == "dry"
    assert mixed.condition_load_mpa == pytest.approx(1.8)
    assert mixed.condition_temp_c == pytest.approx(23)
    assert mixed.condition_thickness_mm == pytest.approx(0.8)
    assert mixed.condition_frequency_hz == pytest.approx(1_000_000)
    assert mixed.test_standard_family == "ISO 527"

    specimen = parse_structured_query("ISO 527-2/1A 拉伸强度 >= 150 MPa").predicates[0]
    assert specimen.test_standard_family == "ISO 527"
    assert specimen.specimen_code == "1A"

    compound = parse_structured_query(_COMPOUND)
    assert compound.polymer_family == "PA66"
    assert len(compound.predicates) == 1
    assert compound.predicates[0].property_name_std == "tensile_strength"
    assert compound.predicates[0].comparator == "gte"
    assert compound.predicates[0].value_si == pytest.approx(150)


def test_parser_overlays_scope_and_uses_llm_only_after_failure() -> None:
    parsed = parse_structured_query(
        "Zytel 70G33L 的拉伸模量是多少？",
        caller_scope_filter="internal",
        allow_cross_doc_join=True,
        min_trust_level="expert_verified",
        llm_parser=lambda _text: (_ for _ in ()).throw(AssertionError("llm")),
    )
    assert parsed.caller_scope_filter == "internal"
    assert parsed.allow_cross_doc_join is True
    assert parsed.min_trust_level == "expert_verified"

    def provide(_text: str) -> MultiPropertyFilterQuery:
        return MultiPropertyFilterQuery(
            grade="FromLLM",
            predicates=[PropertyPredicate(property_name_std="hdt")],
        )

    rescued = parse_structured_query(_UNPARSEABLE, llm_parser=provide, caller_scope_filter="lab")
    assert rescued.grade == "FromLLM"
    assert rescued.caller_scope_filter == "lab"
    assert rescued.predicates[0].property_name_std == "hdt"

    with pytest.raises(StructuredParseError, match="structured_parse_failed"):
        parse_structured_query(_UNPARSEABLE, llm_parser=lambda _text: None)

    def explode(_text: str) -> MultiPropertyFilterQuery:
        raise RuntimeError("llm down")

    with pytest.raises(StructuredParseError, match="structured_parse_failed"):
        parse_structured_query(_UNPARSEABLE_C, llm_parser=explode)


def test_unparseable_mode_a_and_mode_c_do_not_search() -> None:
    hit = _hit(body_text="150 MPa should not be read")
    rerank = SpyRerank()
    retriever, store, embed = _retriever([hit], rerank=rerank)
    mode_a = retriever.query(_UNPARSEABLE, alias_registry={})
    assert mode_a.abstained is True
    assert mode_a.abstention_reason == "structured_parse_failed"
    assert mode_a.route.mode == "A"
    assert mode_a.gated_structured_facts is None
    assert mode_a.supplementary_context == []
    assert mode_a.mechanism_context == []

    mode_c = retriever.query(_UNPARSEABLE_C, alias_registry={})
    assert mode_c.abstained is True
    assert mode_c.abstention_reason == "structured_parse_failed"
    assert mode_c.route.mode == "C"
    assert store.calls == []
    assert embed.calls == 0
    assert rerank.calls == 0


def test_empty_intersection_does_not_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("polymer_kb.query.retriever.execute_pg_gate", _empty_gate)
    rerank = SpyRerank()
    retriever, store, embed = _retriever([_hit()], rerank=rerank)
    response = retriever.query("Zytel 70G33L 的拉伸模量是多少？", alias_registry={})
    assert response.abstained is True
    assert response.abstention_reason == "empty_intersection"
    assert response.gated_structured_facts is not None
    assert response.gated_structured_facts.abstained is True
    assert response.supplementary_context == []
    assert store.calls == []
    assert embed.calls == 0
    assert rerank.calls == 0


def test_mode_a_supplementary_context_is_limited_to_block_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed = _hit(chunk_id="s104-block-and-hdt", block_id="s104-block-and-hdt", score=0.2)
    decoy = _hit(chunk_id="decoy-higher", block_id="decoy-higher", score=0.99, body_text="DECOY")
    gated = GatedQueryResult.model_construct(
        abstained=False,
        abstention_reason=None,
        allow_cross_doc_join=False,
        cross_document_synthesis_warning=False,
        multi_source_values=False,
        multi_condition_bucket_warning=False,
        rows=[],
        allowed_block_ids=["s104-block-and-hdt"],
        buckets=[],
    )
    monkeypatch.setattr(
        "polymer_kb.query.retriever.execute_pg_gate",
        lambda *_args, **_kwargs: gated,
    )
    retriever, store, embed = _retriever([decoy, allowed])
    config = RetrievalConfig(use_rerank=False, use_bm25=False, use_exact=False)
    response = retriever.query("Zytel 70G33L 的拉伸模量是多少？", config=config, alias_registry={})
    assert response.abstained is False
    assert [item.chunk_id for item in response.supplementary_context] == ["s104-block-and-hdt"]
    assert response.mechanism_context == []
    assert store.calls[0]["retrieval_filter"].chunk_ids == ("s104-block-and-hdt",)
    assert embed.calls == 1
    assert "DECOY" not in response.supplementary_context[0].body_text


def test_closed_supplementary_fetch_skips_the_index(monkeypatch: pytest.MonkeyPatch) -> None:
    gated = GatedQueryResult.model_construct(
        abstained=False,
        abstention_reason=None,
        allow_cross_doc_join=False,
        cross_document_synthesis_warning=False,
        multi_source_values=False,
        multi_condition_bucket_warning=False,
        rows=[],
        allowed_block_ids=["s104-block-and-hdt"],
        buckets=[],
    )
    monkeypatch.setattr(
        "polymer_kb.query.retriever.execute_pg_gate",
        lambda *_args, **_kwargs: gated,
    )
    retriever, store, embed = _retriever([_hit(chunk_id="s104-block-and-hdt")])
    config = RetrievalConfig(use_rerank=False, fetch_mode_a_supplementary_context=False)
    response = retriever.query("HDT 220℃", config=config, alias_registry={})
    assert response.abstained is False
    assert response.gated_structured_facts is gated
    assert response.supplementary_context == []
    assert store.calls == []
    assert embed.calls == 0


def test_mode_b_roles_channels_and_abstention() -> None:
    card = _hit(
        chunk_id="card-1",
        chunk_kind="property_card",
        block_type="card",
        trust_level="expert_verified",
    )
    prose = _hit(chunk_id="text-1", block_type="text")
    formula = _hit(chunk_id="formula-1", block_type="formula")
    table = _hit(chunk_id="table-1", block_type="table", body_text="185 MPa raw")
    hits = [card, prose, formula, table]

    retriever, store, _embed = _retriever(hits)
    narrow = retriever.query(_MECH, config=RetrievalConfig.for_experiment("E1"), alias_registry={})
    assert narrow.route.mode == "B"
    assert narrow.abstained is False
    assert store.calls[-1]["retrieval_filter"].chunk_kinds == ("parsed_chunk",)
    assert store.calls[-1]["rrf_k"] == 60
    assert store.calls[-1]["top_k"] == 20
    assert store.calls[-1]["use_bm25"] is False
    ids = {item.chunk_id for item in narrow.mechanism_context}
    assert ids == {"text-1", "formula-1", "table-1"}
    by_id = {item.chunk_id: item for item in narrow.mechanism_context}
    assert by_id["text-1"].evidence_role == "literature_text"
    assert by_id["formula-1"].evidence_role == "literature_text"
    assert by_id["table-1"].evidence_role == "raw_table_context"
    assert by_id["table-1"].can_promote_numbers_as_verified_fact is False
    assert all(item.rerank_score is None for item in narrow.mechanism_context)

    for experiment_id in ("E1", "E2a", "E2b", "E3"):
        config = RetrievalConfig.for_experiment(experiment_id)  # type: ignore[arg-type]
        assert config.include_property_cards is False
    assert RetrievalConfig.for_experiment("E4a").include_property_cards is True
    assert RetrievalConfig.for_experiment("E4b").include_property_cards is True

    rerank = SpyRerank(0.91)
    wide, wide_store, _embed = _retriever(hits, rerank=rerank)
    included = wide.query(_MECH, config=RetrievalConfig.for_experiment("E4b"), alias_registry={})
    assert wide_store.calls[-1]["retrieval_filter"].chunk_kinds == ("parsed_chunk", "property_card")
    assert wide_store.calls[-1]["use_exact"] is True
    card_item = next(item for item in included.mechanism_context if item.chunk_id == "card-1")
    assert card_item.evidence_role == "verified_property_card"
    assert card_item.can_promote_numbers_as_verified_fact is True
    assert card_item.rerank_score == pytest.approx(0.91)
    table_item = next(item for item in included.mechanism_context if item.chunk_id == "table-1")
    assert table_item.evidence_role == "raw_table_context"
    assert table_item.can_promote_numbers_as_verified_fact is False

    low = SpyRerank(0.24)
    low_retriever, _store, _embed = _retriever([prose], rerank=low)
    refused = low_retriever.query(
        _MECH,
        config=RetrievalConfig.for_experiment("E3"),
        alias_registry={},
    )
    assert refused.abstained is True
    assert refused.abstention_reason == "low_relevance"
    assert refused.mechanism_context == []

    quiet = SpyRerank()
    empty, _store, _embed = _retriever([], rerank=quiet)
    missing = empty.query(_MECH, config=RetrievalConfig.for_experiment("E3"), alias_registry={})
    assert missing.abstained is True
    assert missing.abstention_reason == "no_evidence"
    assert quiet.calls == 0

    bare, _store, _embed = _retriever([prose], rerank=None)
    with pytest.raises(RuntimeError, match="rerank_fn is required"):
        bare.query(_MECH, config=RetrievalConfig.for_experiment("E3"), alias_registry={})


def test_classify_evidence_role_keeps_raw_tables_unverified() -> None:
    assert classify_evidence_role(_hit(chunk_kind="property_card", block_type="card")) == (
        "verified_property_card"
    )
    assert classify_evidence_role(_hit(block_type="text")) == "literature_text"
    assert classify_evidence_role(_hit(block_type="formula")) == "literature_text"
    assert classify_evidence_role(_hit(block_type="table")) == "raw_table_context"


def test_header_and_footnote_survive_body_truncation() -> None:
    assert MAX_HEADER_CHARS == 400
    assert MAX_FOOTNOTE_CHARS == 500
    assert MAX_BODY_CHARS == 2300
    header = "H" * 300
    footnote = "F" * 350
    body = "B" * 6000
    hit = _hit(header_context=header, body_text=body, footnote_text=footnote, block_type="table")
    rendered = format_rerank_document(hit)
    assert f"[Header]\n{header}" in rendered
    assert f"[Footnote]\n{footnote}" in rendered
    assert "B" * 2300 in rendered
    assert "B" * 2301 not in rendered
    assert rendered.index("[Header]") < rendered.index("[Body]") < rendered.index("[Footnote]")

    huge_header = "H" * 400
    huge_footnote = "F" * 500
    huge = _hit(
        header_context="H" * 10000,
        body_text="B" * 10000,
        footnote_text="F" * 10000,
        block_type="table",
    )
    clipped = format_rerank_document(huge)
    assert f"[Header]\n{huge_header}" in clipped
    assert "H" * 401 not in clipped
    assert f"[Footnote]\n{huge_footnote}" in clipped
    assert "F" * 501 not in clipped
    assert "B" * 2300 in clipped
    assert "B" * 2301 not in clipped

    seen: list[str] = []

    def rerank(query: str, documents: Sequence[str], top_n: int | None) -> list[tuple[int, float]]:
        seen.extend(documents)
        return [(0, 0.88)]

    ranked = rerank_hits(_MECH, [hit], rerank_fn=rerank, top_k=5)
    assert len(ranked) == 1
    assert ranked[0][1] == pytest.approx(0.88)
    assert f"[Header]\n{header}" in seen[0]
    assert f"[Footnote]\n{footnote}" in seen[0]
    assert "B" * 2300 in seen[0]
    assert "B" * 2301 not in seen[0]


def test_rerank_tie_break_and_dashscope_wrapper() -> None:
    hits = [_hit(chunk_id="a"), _hit(chunk_id="b"), _hit(chunk_id="c")]

    def tie(_query: str, _docs: Sequence[str], _top_n: int | None) -> list[tuple[int, float]]:
        return [(2, 0.5), (0, 0.5), (1, 0.4)]

    ranked = rerank_hits("q", hits, rerank_fn=tie, top_k=3)
    assert [hit.chunk_id for hit, _score in ranked] == ["a", "c", "b"]
    with pytest.raises(ValueError, match="top_k"):
        rerank_hits("q", hits, rerank_fn=tie, top_k=0)

    class FakeClient:
        def rerank(
            self,
            query: str,
            documents: Sequence[str],
            model_id: str = "gte-rerank-v2",
            top_n: int | None = None,
        ) -> RerankResponse:
            self.args = (query, list(documents), model_id, top_n)
            return RerankResponse(
                results=[
                    RerankItem(index=1, relevance_score=0.2),
                    RerankItem(index=0, relevance_score=0.8),
                ],
                model_id=model_id,
                from_cache=False,
            )

    client = FakeClient()
    wrapped = dashscope_reranker(client, model_id="gte-rerank-v2")
    assert wrapped("q", ["one", "two"], 2) == [(1, 0.2), (0, 0.8)]
    assert client.args == ("q", ["one", "two"], "gte-rerank-v2", 2)


def test_query_response_as_dict_and_mode_c_keeps_facts_when_literature_abstains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gated = GatedQueryResult.model_construct(
        abstained=False,
        abstention_reason=None,
        allow_cross_doc_join=False,
        cross_document_synthesis_warning=False,
        multi_source_values=False,
        multi_condition_bucket_warning=False,
        rows=[],
        allowed_block_ids=[],
        buckets=[],
    )
    monkeypatch.setattr(
        "polymer_kb.query.retriever.execute_pg_gate",
        lambda *_args, **_kwargs: gated,
    )
    retriever, store, _embed = _retriever([])
    config = RetrievalConfig(use_rerank=False, use_dense=False, use_bm25=True, use_exact=False)
    response = retriever.query(_COMPOUND, config=config, alias_registry={})
    assert response.route.mode == "C"
    assert response.abstained is False
    assert response.abstention_reason is None
    assert response.gated_structured_facts is gated
    assert response.mechanism_context == []
    assert store.calls
    payload = response.as_dict()
    assert payload["abstained"] is False
    assert payload["route"]["mode"] == "C"
    assert isinstance(payload["route"]["trigger_reasons"], list)
    assert payload["gated_structured_facts"]["allowed_block_ids"] == []
    assert payload["experiment_id"] is None

    failed = QueryResponse(
        query=_UNPARSEABLE,
        route=route_query(_UNPARSEABLE),
        abstained=True,
        abstention_reason="structured_parse_failed",
        gated_structured_facts=None,
        supplementary_context=[],
        mechanism_context=[],
    )
    dumped = failed.as_dict()
    assert dumped["abstention_reason"] == "structured_parse_failed"
    assert isinstance(dumped["route"]["trigger_reasons"], list)


def _real_doc_ids() -> tuple[str, ...]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT doc_id FROM raw_documents WHERE doc_id = ANY(%s) ORDER BY doc_id",
            (list(_REAL_DOCS),),
        ).fetchall()
    return tuple(str(row[0]) for row in rows)


def _purge_s303() -> None:
    statements = (
        """
        DELETE FROM review_queue
        WHERE doc_id LIKE 's303-%'
           OR COALESCE(prop_id, '') LIKE 's303-%'
           OR COALESCE(block_id, '') LIKE 's303-%'
        """,
        """
        DELETE FROM material_properties
        WHERE prop_id LIKE 's303-%'
           OR doc_id LIKE 's303-%'
           OR grade_id LIKE 's303-%'
           OR block_id LIKE 's303-%'
        """,
        """
        DELETE FROM milvus_sync_outbox
        WHERE doc_id LIKE 's303-%' OR chunk_id LIKE 's303-%'
        """,
        """
        DELETE FROM entity_relations
        WHERE COALESCE(doc_id, '') LIKE 's303-%'
           OR source_grade_id LIKE 's303-%'
           OR target_grade_id LIKE 's303-%'
        """,
        """
        DELETE FROM entity_aliases
        WHERE grade_id LIKE 's303-%'
           OR alias_text ILIKE 's303%'
           OR alias_normalized ILIKE 's303%'
        """,
        """
        DELETE FROM parsed_blocks
        WHERE block_id LIKE 's303-%' OR doc_id LIKE 's303-%'
        """,
        """
        DELETE FROM material_grades
        WHERE grade_id LIKE 's303-%' OR canonical_grade ILIKE 's303%'
        """,
        """
        DELETE FROM raw_documents
        WHERE doc_id LIKE 's303-%' OR revision_group_key LIKE 's303-%'
        """,
    )
    with connect() as conn:
        for statement in statements:
            conn.execute(statement)
        exists = conn.execute("SELECT to_regclass('public.pg_fallback_chunks')").fetchone()
        if exists is not None and exists[0] is not None:
            conn.execute(
                """
                DELETE FROM pg_fallback_chunks
                WHERE starts_with(doc_id, 's303-')
                   OR starts_with(chunk_id, 's303-')
                   OR starts_with(block_id, 's303-')
                """
            )


def _s303_residue() -> dict[str, int]:
    checks = {
        "docs": """
            SELECT COUNT(*) FROM raw_documents
            WHERE doc_id LIKE 's303-%' OR revision_group_key LIKE 's303-%'
        """,
        "blocks": """
            SELECT COUNT(*) FROM parsed_blocks
            WHERE doc_id LIKE 's303-%' OR block_id LIKE 's303-%'
        """,
        "props": """
            SELECT COUNT(*) FROM material_properties
            WHERE doc_id LIKE 's303-%' OR prop_id LIKE 's303-%'
               OR grade_id LIKE 's303-%' OR block_id LIKE 's303-%'
        """,
        "grades": """
            SELECT COUNT(*) FROM material_grades
            WHERE grade_id LIKE 's303-%' OR canonical_grade ILIKE 's303%'
        """,
        "aliases": """
            SELECT COUNT(*) FROM entity_aliases
            WHERE grade_id LIKE 's303-%'
               OR alias_text ILIKE 's303%'
               OR alias_normalized ILIKE 's303%'
        """,
        "relations": """
            SELECT COUNT(*) FROM entity_relations
            WHERE COALESCE(doc_id, '') LIKE 's303-%'
               OR source_grade_id LIKE 's303-%'
               OR target_grade_id LIKE 's303-%'
        """,
        "outbox": """
            SELECT COUNT(*) FROM milvus_sync_outbox
            WHERE doc_id LIKE 's303-%' OR chunk_id LIKE 's303-%'
        """,
        "queue": """
            SELECT COUNT(*) FROM review_queue
            WHERE doc_id LIKE 's303-%'
               OR COALESCE(prop_id, '') LIKE 's303-%'
               OR COALESCE(block_id, '') LIKE 's303-%'
        """,
    }
    leftover: dict[str, int] = {}
    with connect() as conn:
        for name, sql in checks.items():
            count = int(conn.execute(sql).fetchone()[0])
            if count:
                leftover[name] = count
    return leftover


def _vec(x0: float, x1: float = 0.0) -> list[float]:
    raw = [0.0] * _DIM
    raw[0] = x0
    raw[1] = x1
    norm = math.sqrt(x0 * x0 + x1 * x1)
    raw[0] /= norm
    raw[1] /= norm
    return raw


def _insert_doc(conn: Any, doc_id: str) -> None:
    conn.execute(
        """
        INSERT INTO raw_documents (
            doc_id, sha256, revision_group_key, doc_revision, is_latest_revision,
            doc_type, polymer_family, manufacturer, scope_tag, parse_status
        ) VALUES (
            %(doc_id)s, %(sha256)s, %(group)s, 'v1', TRUE,
            'TDS', 'PA66', 's303-lab', 'public', 'ready_for_index'
        )
        """,
        {"doc_id": doc_id, "sha256": _sha("doc:" + doc_id), "group": doc_id + "-group"},
    )


def _insert_grade(conn: Any, grade_id: str, canonical: str) -> None:
    conn.execute(
        """
        INSERT INTO material_grades (grade_id, canonical_grade, polymer_family, manufacturer)
        VALUES (%s, %s, 'PA66', 's303-lab')
        """,
        (grade_id, canonical),
    )


def _insert_block(conn: Any, block_id: str, doc_id: str, *, block_type: str, text: str) -> None:
    grid = None
    if block_type == "table":
        grid = Jsonb({"has_valid_header": True, "header_row_count": 1, "cells": []})
    conn.execute(
        """
        INSERT INTO parsed_blocks (
            block_id, doc_id, parser_run_id, is_active_parse, page_no,
            reading_order_idx, block_type, section_path, content_text,
            table_grid_json, linked_footnote_text, content_hash
        ) VALUES (
            %(block_id)s, %(doc_id)s, 's303', TRUE, 1,
            0, %(block_type)s, 'Body', %(text)s,
            %(grid)s, %(footnote)s, %(content_hash)s
        )
        """,
        {
            "block_id": block_id,
            "doc_id": doc_id,
            "block_type": block_type,
            "text": text,
            "grid": grid,
            "footnote": "s303 footnote",
            "content_hash": _sha("block:" + block_id),
        },
    )


def _insert_prop(
    conn: Any,
    *,
    prop_id: str,
    doc_id: str,
    block_id: str,
    grade_id: str,
    property_name: str,
    si: float,
) -> None:
    category = "Mechanical" if property_name.startswith("tensile_") else "Thermal"
    unit = "MPa"
    conn.execute(
        """
        INSERT INTO material_properties (
            prop_id, doc_id, block_id, grade_id,
            property_category, property_name_std, property_name_raw,
            value_role, raw_value_str, raw_unit, value_relation,
            si_lower, si_lower_inclusive, si_upper, si_upper_inclusive,
            is_approximate, si_unit,
            condition_state, evidence_quote, evidence_page,
            trust_level, review_status, conflict_group_id, is_latest_revision
        ) VALUES (
            %(prop_id)s, %(doc_id)s, %(block_id)s, %(grade_id)s,
            %(category)s, %(property_name)s, %(property_name)s,
            'typical', %(raw)s, %(unit)s, 'exact',
            %(si)s, TRUE, %(si)s, TRUE,
            FALSE, %(unit)s,
            'unspecified', %(quote)s, 1,
            'model_extracted', 'auto_approved', NULL, TRUE
        )
        """,
        {
            "prop_id": prop_id,
            "doc_id": doc_id,
            "block_id": block_id,
            "grade_id": grade_id,
            "category": category,
            "property_name": property_name,
            "raw": str(si),
            "quote": str(si),
            "unit": unit,
            "si": si,
        },
    )


def _chunk(
    block_id: str,
    doc_id: str,
    text: str,
    *,
    block_type: str,
    vector: list[float],
    header: str,
    footnote: str,
) -> Any:
    block = {
        "block_id": block_id,
        "block_type": block_type,
        "page_no": 1,
        "content_text": text,
        "section_path": header,
        "linked_footnote_text": footnote,
        "bbox": [],
    }
    doc = {
        "doc_id": doc_id,
        "doc_type": "TDS",
        "polymer_family": "PA66",
        "scope_tag": "public",
    }
    chunk = build_parsed_chunk(block, doc)
    return replace(
        chunk,
        header_context=header,
        body_text=text,
        footnote_text=footnote,
        searchable_text="\n".join(part for part in (header, text, footnote) if part),
        dense_vector=vector,
    )


class _RecordingStore:
    def __init__(self, inner: MilvusIndexStore) -> None:
        self.inner = inner
        self.calls: list[dict[str, Any]] = []

    def hybrid_search(self, query_text: str, **kwargs: Any) -> list[SearchHit]:
        self.calls.append({"query_text": query_text, **kwargs})
        return self.inner.hybrid_search(query_text, **kwargs)


def _drop_s303(store: MilvusIndexStore) -> list[str]:
    if store.collection_name != _COLLECTION:
        raise RuntimeError(f"refusing to drop {store.collection_name}")
    if store.collection_name == _REAL_COLLECTION:
        raise RuntimeError("refusing to drop the production collection")
    if store.client.has_collection(_COLLECTION):
        store.client.drop_collection(_COLLECTION)
    return list(store.client.list_collections())


@pytest.fixture(scope="module")
def s303_index() -> Iterator[tuple[MilvusIndexStore, list[float], bool]]:
    before_docs = _real_doc_ids()
    store = MilvusIndexStore(uri=get_settings().milvus_uri, collection_name=_COLLECTION)
    had_real_collection = store.client.has_collection(_REAL_COLLECTION)
    query_vector = _vec(1.0, 0.0)
    try:
        names = _drop_s303(store)
        assert _COLLECTION not in names
        assert (_REAL_COLLECTION in names) == had_real_collection
        _purge_s303()
        with connect() as conn:
            _insert_doc(conn, "s303-doc-a")
            _insert_doc(conn, "s303-doc-c")
            _insert_grade(conn, "s303-grade-a", "S303scope 70G33L")
            _insert_grade(conn, "s303-grade-c", "S303fiber 70G33L")
            _insert_block(
                conn,
                "s303-block-allowed",
                "s303-doc-a",
                block_type="text",
                text="ALLOWED-SCOPE-s303 tensile modulus",
            )
            _insert_block(
                conn,
                "s303-block-table",
                "s303-doc-c",
                block_type="table",
                text="玻纤增强提高拉伸强度的作用机理",
            )
            _insert_prop(
                conn,
                prop_id="s303-prop-mod",
                doc_id="s303-doc-a",
                block_id="s303-block-allowed",
                grade_id="s303-grade-a",
                property_name="tensile_modulus",
                si=9800,
            )
            _insert_prop(
                conn,
                prop_id="s303-prop-str",
                doc_id="s303-doc-c",
                block_id="s303-block-table",
                grade_id="s303-grade-c",
                property_name="tensile_strength",
                si=185,
            )
        store.ensure_ready()
        store.upsert_chunks(
            [
                _chunk(
                    "s303-block-allowed",
                    "s303-doc-a",
                    "ALLOWED-SCOPE-s303 tensile modulus",
                    block_type="text",
                    vector=_vec(0.8, 0.6),
                    header="allowed header",
                    footnote="allowed footnote",
                ),
                _chunk(
                    "s303-block-decoy",
                    "s303-doc-decoy",
                    "DECOY-UNRELATED-s303",
                    block_type="text",
                    vector=_vec(1.0, 0.0),
                    header="decoy header",
                    footnote="decoy footnote",
                ),
                _chunk(
                    "s303-block-table",
                    "s303-doc-c",
                    "玻纤增强提高拉伸强度的作用机理与变化规律",
                    block_type="table",
                    vector=_vec(0.6, 0.8),
                    header="table header s303",
                    footnote="table footnote s303",
                ),
            ]
        )
        store.flush()
        yield store, query_vector, had_real_collection
    finally:
        remaining: list[str] = []
        try:
            remaining = _drop_s303(store)
            assert store.client.has_collection(_REAL_COLLECTION) == had_real_collection
        finally:
            store.close()
        assert _COLLECTION not in remaining
        assert (_REAL_COLLECTION in remaining) == had_real_collection
        _purge_s303()
        assert _s303_residue() == {}
        assert _real_doc_ids() == before_docs


def test_live_mode_a_scopes_supplementary_context_to_g_rows_block_ids(
    s303_index: tuple[MilvusIndexStore, list[float], bool],
) -> None:
    store, query_vector, had_real_collection = s303_index
    assert store.collection_name == _COLLECTION
    assert store.client.has_collection(_REAL_COLLECTION) == had_real_collection
    control = store.hybrid_search(
        "control",
        query_vector=query_vector,
        retrieval_filter=RetrievalFilter(is_searchable=True, caller_scope_filter="public"),
        top_k=3,
        use_dense=True,
        use_bm25=False,
        use_exact=False,
    )
    assert control[0].chunk_id == "s303-block-decoy"
    allowed_score = next(hit.score for hit in control if hit.chunk_id == "s303-block-allowed")
    assert control[0].score > allowed_score

    recording = _RecordingStore(store)

    def embed(_texts: Sequence[str]) -> list[list[float]]:
        return [list(query_vector)]

    retriever = HybridRetriever(
        recording,
        embed,
        rerank_fn=None,
        database_url=get_settings().database_url,
        conn=None,
    )
    config = RetrievalConfig(
        use_dense=True,
        use_bm25=False,
        use_exact=False,
        use_rerank=False,
        include_property_cards=False,
        enable_mode_a_routing=True,
        fetch_mode_a_supplementary_context=True,
    )
    response = retriever.query("S303scope 70G33L 的拉伸模量是多少？", config=config)
    assert response.route.mode == "A"
    assert response.abstained is False
    assert response.gated_structured_facts is not None
    assert response.gated_structured_facts.allowed_block_ids == ["s303-block-allowed"]
    assert [item.chunk_id for item in response.supplementary_context] == ["s303-block-allowed"]
    assert all("DECOY-UNRELATED-s303" not in item.body_text for item in response.supplementary_context)
    assert recording.calls
    assert recording.calls[0]["retrieval_filter"].chunk_ids == ("s303-block-allowed",)
    assert store.client.has_collection(_REAL_COLLECTION) == had_real_collection


def test_live_mode_c_keeps_structured_facts_apart_from_raw_table_context(
    s303_index: tuple[MilvusIndexStore, list[float], bool],
) -> None:
    store, query_vector, had_real_collection = s303_index

    def embed(_texts: Sequence[str]) -> list[list[float]]:
        return [list(query_vector)]

    def rerank(
        _query: str,
        documents: Sequence[str],
        _top_n: int | None,
    ) -> list[tuple[int, float]]:
        return [(index, 0.9) for index in range(len(documents))]

    retriever = HybridRetriever(
        store,
        embed,
        rerank_fn=rerank,
        database_url=get_settings().database_url,
        conn=None,
    )
    response = retriever.query(_COMPOUND, config=RetrievalConfig.for_experiment("E4b"))
    assert response.route.mode == "C"
    assert response.abstained is False
    assert response.gated_structured_facts is not None
    assert response.gated_structured_facts.rows
    assert response.mechanism_context
    assert all(isinstance(row, GatedPropertyFact) for row in response.gated_structured_facts.rows)
    raw = [item for item in response.mechanism_context if item.evidence_role == "raw_table_context"]
    assert raw
    assert raw[0].chunk_id == "s303-block-table"
    assert raw[0].can_promote_numbers_as_verified_fact is False
    assert all(
        getattr(row, "evidence_role", None) != "raw_table_context"
        for row in response.gated_structured_facts.rows
    )
    assert response.gated_structured_facts is not response.mechanism_context
    assert store.collection_name == _COLLECTION
    assert store.client.has_collection(_REAL_COLLECTION) == had_real_collection
    assert store.client.has_collection(_COLLECTION)
