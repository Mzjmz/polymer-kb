"""Offline tests for Stage 10.5-A (`W105-03`) pure-RAG science fixes:
- Router/PG-Gate scientific fixes (B5/B6, Top-N/Pareto routing, thickness_envelope_max)
- Answerer Mode C empty-gate Near-Miss preservation
"""

from __future__ import annotations

from typing import Any

import pytest

from polymer_kb.query.answerer import synthesize_grounded_answer
from polymer_kb.query.models import (
    CellCitation,
    ConditionEcho,
    GatedPropertyFact,
    GatedQueryResult,
    MultiPropertyFilterQuery,
    PropertyPredicate,
)
from polymer_kb.query.pg_gate import (
    _apply_sort_and_top_n,
    _compute_pareto_grade_ids,
    _eval_predicate_near_miss,
)
from polymer_kb.query.retriever import EvidenceItem, QueryResponse
from polymer_kb.query.router import (
    RouteDecision,
    StructuredParseError,
    detect_query_intent_signals,
    parse_structured_query,
    route_query,
)


def _mk_fact(
    gid: str,
    doc_id: str,
    prop: str,
    lo: float | None,
    hi: float | None,
    *,
    unit: str = "MPa",
    condition_state: str | None = "dry",
    test_standard_family: str | None = None,
    condition_thickness_mm: float | None = None,
    condition_load_mpa: float | None = None,
    condition_extra_json: dict[str, Any] | None = None,
) -> GatedPropertyFact:
    return GatedPropertyFact(
        prop_id=f"{gid}-{doc_id}-{prop}-{condition_state}-{condition_load_mpa}",
        doc_id=doc_id,
        doc_revision="v1",
        block_id=f"b-{doc_id}",
        grade_id=gid,
        canonical_grade=gid,
        polymer_family="PA66",
        property_category="Mechanical",
        property_name_std=prop,
        value_role="typical",
        value_relation="exact" if (lo is not None and lo == hi) else "range_closed",
        si_lower=lo,
        si_lower_inclusive=True,
        si_upper=hi,
        si_upper_inclusive=True,
        is_approximate=False,
        si_unit=unit,
        trust_level="model_extracted",
        review_status="auto_approved",
        scope_tag="public",
        match_certainty="strict_guaranteed",
        predicate_idx=0,
        conditions=ConditionEcho(
            condition_state=condition_state,  # type: ignore[arg-type]
            test_standard_family=test_standard_family,
            condition_thickness_mm=condition_thickness_mm,
            condition_load_mpa=condition_load_mpa,
            condition_extra_json=condition_extra_json or {},
        ),
        citation=CellCitation(doc_id=doc_id, block_id=f"b-{doc_id}"),
    )


# ---------------------------------------------------------------------------
# 1. Router fixes (B5 + operator-less Top-N / Pareto + thickness_envelope_max)
# ---------------------------------------------------------------------------


def test_pes_ppsu_not_collapsed_to_psu() -> None:
    for q in ("PES membrane", "polyethersulfone hollow fiber", "PPSU tray", "polyphenylsulfone"):
        assert "PSU" not in detect_query_intent_signals(q).soft_families
    assert detect_query_intent_signals("PSU ultrafiltration membrane").soft_families == ("PSU",)


@pytest.mark.parametrize(
    "query",
    [
        "PVC 拉伸强度 >= 50 MPa 牌号",
        "PS 耐高温牌号",
        "PPO 拉伸强度 >= 60 MPa 牌号",
        "EPDM 拉伸强度 >= 10 MPa 牌号",
        "PA610 拉伸强度 >= 60 MPa 牌号",
        "SBS 断裂伸长率 >= 300% 牌号",
        "PEKK HDT >= 250 °C 牌号",
    ],
)
def test_unsupported_polymers_fail_closed(query: str) -> None:
    with pytest.raises(StructuredParseError, match="unsupported_polymer_family"):
        parse_structured_query(query)


@pytest.mark.parametrize(
    "query",
    [
        "aspect ratio effect on tensile strength of PA66 >= 100 MPa",
        "sanitation grades of PP with tensile strength >= 30 MPa",
        "evaluate PA66 grades with HDT >= 200 °C",
        "paste extrusion of PA66 with tensile strength >= 80 MPa",
    ],
)
def test_unsupported_polymer_regex_no_word_boundary_false_match(query: str) -> None:
    parsed = parse_structured_query(query)
    assert parsed.polymer_family in {"PA66", "PP"}


def test_operatorless_top_n_and_pareto_routing_and_mode_b_guard() -> None:
    q1 = "列出干态拉伸强度最高的前3个 PA66 牌号。"
    assert route_query(q1).mode == "A"
    p1 = parse_structured_query(q1)
    assert p1.polymer_family == "PA66"
    assert p1.top_n == 3
    assert p1.sort_by == "tensile_strength"
    assert p1.sort_direction == "desc"

    q2 = "List the top 2 EPOXY grades by tensile strength."
    assert route_query(q2).mode == "A"
    p2 = parse_structured_query(q2)
    assert p2.polymer_family == "EPOXY"
    assert p2.top_n == 2
    assert p2.sort_by == "tensile_strength"

    q3 = "兼顾高干态拉伸强度和高缺口冲击强度的 PA66 牌号有哪些（Pareto 最优）？"
    assert route_query(q3).mode == "A"
    p3 = parse_structured_query(q3)
    assert p3.polymer_family == "PA66"
    assert p3.compute_pareto is True
    assert {pr.property_name_std for pr in p3.predicates} == {
        "tensile_strength",
        "notched_impact_kj_m2",
    }

    q4 = "在拉伸强度和断裂伸长率之间做帕累托权衡的PLA牌号"
    assert route_query(q4).mode == "A"
    p4 = parse_structured_query(q4)
    assert p4.polymer_family == "PLA"
    assert p4.compute_pareto is True
    assert {pr.property_name_std for pr in p4.predicates} == {
        "tensile_strength",
        "elongation_at_break",
    }

    # Pure mechanism questions without grade selection stay Mode B.
    for mech_q in (
        "哪种增韧剂提高冲击效果最好？",
        "兼顾阻燃和增韧的机理是什么？",
    ):
        assert route_query(mech_q).mode == "B"


def test_thickness_envelope_max_restricted_to_ul94() -> None:
    q_ul = parse_structured_query("筛选 UL94 >= V-0 且厚度 <= 1.6 mm 的 PC 牌号")
    assert q_ul.predicates[0].property_name_std == "ul94_rating"
    assert q_ul.predicates[0].thickness_envelope_max is True

    # Impact specimen thickness <= 4 mm must NOT be treated as an envelope max.
    q_imp = parse_structured_query("筛选缺口冲击强度 >= 10 kJ/m2 且厚度 4 mm 的 PA66 牌号")
    assert q_imp.predicates[0].thickness_envelope_max is False


# ---------------------------------------------------------------------------
# 2. PG Gate & Answerer fixes (B6)
# ---------------------------------------------------------------------------


def test_pareto_is_condition_and_doc_aware() -> None:
    # gA: dry / 0.45 MPa HDT = 250 C, gB: conditioned / 1.8 MPa HDT = 220 C.
    # gA must NOT falsely dominate gB across incompatible condition buckets.
    facts = [
        _mk_fact("gA", "dA", "tensile_strength", 200.0, 200.0, condition_state="dry", test_standard_family="ISO 527"),
        _mk_fact("gA", "dA", "hdt", 250.0, 250.0, unit="°C", condition_state="dry", test_standard_family="ISO 75", condition_load_mpa=0.45),
        _mk_fact("gB", "dB", "tensile_strength", 180.0, 180.0, condition_state="dry", test_standard_family="ISO 527"),
        _mk_fact("gB", "dB", "hdt", 220.0, 220.0, unit="°C", condition_state="conditioned", test_standard_family="ISO 75", condition_load_mpa=1.8),
    ]
    q = MultiPropertyFilterQuery(
        predicates=[
            PropertyPredicate(property_name_std="tensile_strength", comparator="gte", value_si=100.0),
            PropertyPredicate(property_name_std="hdt", comparator="gte", value_si=150.0),
        ],
        compute_pareto=True,
    )
    assert _compute_pareto_grade_ids(facts, q) == ["gA", "gB"]

    # Conservative sort: multi-bucket grade takes worst-case (min for desc).
    sort_facts = [
        _mk_fact("gA", "dA", "tensile_strength", 200.0, 200.0, condition_state="dry"),
        _mk_fact("gA", "dA", "tensile_strength", 120.0, 120.0, condition_state="conditioned"),
        _mk_fact("gB", "dB", "tensile_strength", 150.0, 150.0, condition_state="dry"),
    ]
    q_sort = MultiPropertyFilterQuery(
        predicates=[PropertyPredicate(property_name_std="tensile_strength", comparator="gte", value_si=100.0)],
        sort_by="tensile_strength",
        sort_direction="desc",
    )
    ordered = _apply_sort_and_top_n(sort_facts, q_sort)
    assert ordered[0].grade_id == "gB"


def test_pareto_natural_direction_for_operatorless_predicates() -> None:
    facts = [
        _mk_fact("gA", "dA", "tensile_strength", 200.0, 200.0),
        _mk_fact("gA", "dA", "density", 1.35, 1.35, unit="g/cm3"),
        _mk_fact("gB", "dB", "tensile_strength", 170.0, 170.0),
        _mk_fact("gB", "dB", "density", 1.20, 1.20, unit="g/cm3"),
        _mk_fact("gC", "dC", "tensile_strength", 160.0, 160.0),
        _mk_fact("gC", "dC", "density", 1.38, 1.38, unit="g/cm3"),
    ]
    q = MultiPropertyFilterQuery(
        predicates=[
            PropertyPredicate(property_name_std="tensile_strength"),
            PropertyPredicate(property_name_std="density"),
        ],
        compute_pareto=True,
    )
    assert _compute_pareto_grade_ids(facts, q) == ["gA", "gB"]


def test_near_miss_half_bounded_and_eq_range_fixes() -> None:
    pred_gte = PropertyPredicate(property_name_std="tensile_strength", comparator="gte", value_si=70.0)
    out_gte = _eval_predicate_near_miss(
        pred_gte,
        [{"property_name_std": "tensile_strength", "value_role": "typical", "si_lower": None, "si_upper": 80.0, "si_unit": "MPa"}],
    )
    assert out_gte["status"] != "satisfied"

    pred_lte = PropertyPredicate(property_name_std="tensile_strength", comparator="lte", value_si=120.0)
    out_lte = _eval_predicate_near_miss(
        pred_lte,
        [{"property_name_std": "tensile_strength", "value_role": "typical", "si_lower": 100.0, "si_upper": None, "si_unit": "MPa"}],
    )
    assert out_lte["status"] != "satisfied"

    pred_btw = PropertyPredicate(property_name_std="tensile_strength", comparator="between", value_si_min=90.0, value_si_max=110.0)
    out_btw = _eval_predicate_near_miss(
        pred_btw,
        [{"property_name_std": "tensile_strength", "value_role": "typical", "si_lower": 100.0, "si_upper": None, "si_unit": "MPa"}],
    )
    assert out_btw["status"] != "satisfied"

    pred_eq = PropertyPredicate(property_name_std="tensile_strength", comparator="eq", value_si=100.0)
    out_eq = _eval_predicate_near_miss(
        pred_eq,
        [{"property_name_std": "tensile_strength", "value_role": "typical", "value_relation": "range_closed", "si_lower": 100.0, "si_upper": 120.0, "si_unit": "MPa"}],
    )
    assert out_eq["status"] != "satisfied"


def test_mode_c_empty_gate_and_mechanism_abstain_preserves_near_miss() -> None:
    gated = GatedQueryResult(
        abstained=True,
        abstention_reason="empty_intersection",
        allow_cross_doc_join=False,
        cross_document_synthesis_warning=False,
        multi_source_values=False,
        multi_condition_bucket_warning=False,
        rows=[],
        allowed_block_ids=[],
        buckets=[],
        near_miss_candidates=[
            {
                "grade_id": "g_near",
                "canonical_grade": "PA66-Near",
                "polymer_family": "PA66",
                "satisfied_count": 1,
                "total_predicates": 2,
                "predicate_gaps": ["tensile_strength: 175 MPa vs required >= 185 MPa (-5.4%)"],
            }
        ],
    )
    ctx_hit = EvidenceItem(
        chunk_id="blk_1",
        chunk_kind="parsed_chunk",
        block_type="text",
        evidence_role="literature_text",
        can_promote_numbers_as_verified_fact=False,
        doc_id="doc_1",
        block_id="blk_1",
        doc_type="PAPER",
        polymer_family="PA66",
        canonical_grade="",
        page_no=1,
        bbox_json="[]",
        trust_level="model_extracted",
        scope_tag="public",
        header_context="Toughening mechanism",
        body_text="mechanism text",
        footnote_text="",
        searchable_text="mechanism text",
        retrieval_score=0.88,
        rerank_score=0.91,
        channels=("dense", "bm25"),
        surrounding_context="",
    )
    response = QueryResponse(
        query="筛选拉伸强度 >= 185 MPa 的 PA66 牌号并解释增韧机理",
        route=RouteDecision(
            mode="C",
            triggered_mode_a=True,
            trigger_reasons=("comparator_or_range",),
            has_mechanism_intent=True,
            routing_enabled=True,
        ),
        abstained=False,
        abstention_reason=None,
        gated_structured_facts=gated,
        supplementary_context=[],
        mechanism_context=[ctx_hit],
        mechanism_query="解释增韧机理",
    )

    def _abstain_synth(_query: str, _passages: Any) -> str:
        return "ABSTAIN: insufficient evidence in provided context"

    ans = synthesize_grounded_answer(response, synthesize_fn=_abstain_synth)
    assert ans.abstained is True
    assert ans.structured_answer_text is not None
    assert "PA66-Near" in ans.structured_answer_text
    assert "175 MPa" in ans.structured_answer_text


def test_p1_6_causal_superlative_mode_b_guard() -> None:
    for causal_q in (
        "为什么 PA66 牌号的拉伸强度最高？",
        "PA66 牌号中拉伸强度最高一般是什么原因？",
        "Why do PA66 grades have the highest tensile strength?",
    ):
        assert route_query(causal_q).mode == "B", causal_q


def test_p2_10_chinese_two_digit_top_n_and_mixed_pareto_objectives() -> None:
    q_cn = "前十二个 PA66 拉伸强度最高牌号"
    assert route_query(q_cn).mode == "A"
    parsed = parse_structured_query(q_cn)
    assert parsed.top_n == 12
    assert parsed.sort_by == "tensile_strength"
    assert parsed.sort_direction == "desc"

    facts = [
        _mk_fact("gA", "dA", "tensile_strength", 200.0, 200.0),
        _mk_fact("gA", "dA", "density", 1.35, 1.35, unit="g/cm3"),
        _mk_fact("gB", "dB", "tensile_strength", 170.0, 170.0),
        _mk_fact("gB", "dB", "density", 1.20, 1.20, unit="g/cm3"),
        _mk_fact("gC", "dC", "tensile_strength", 160.0, 160.0),
        _mk_fact("gC", "dC", "density", 1.38, 1.38, unit="g/cm3"),
    ]
    q_mix = MultiPropertyFilterQuery(
        predicates=[
            PropertyPredicate(property_name_std="tensile_strength", comparator="gte", value_si=100.0),
            PropertyPredicate(property_name_std="density"),
        ],
        compute_pareto=True,
    )
    assert _compute_pareto_grade_ids(facts, q_mix) == ["gA", "gB"]


def test_p1_7_eq_range_gap_and_half_bounded_sort_pareto_and_direction_norm() -> None:
    pred_eq = PropertyPredicate(property_name_std="tensile_strength", comparator="eq", value_si=100.0)
    out_eq = _eval_predicate_near_miss(
        pred_eq,
        [{"property_name_std": "tensile_strength", "value_role": "typical", "value_relation": "range_closed", "si_lower": 100.0, "si_upper": 120.0, "si_unit": "MPa"}],
    )
    assert out_eq["status"] != "satisfied"
    assert out_eq["rel_gap"] is not None and out_eq["rel_gap"] >= 0.19
    assert "+20.0%" in out_eq["gap_text"]
    assert "+0.0%" not in out_eq["gap_text"]

    out_eq_exact_tag = _eval_predicate_near_miss(
        pred_eq,
        [{"property_name_std": "tensile_strength", "value_role": "typical", "value_relation": "exact", "si_lower": 100.0, "si_upper": 120.0, "si_unit": "MPa"}],
    )
    assert out_eq_exact_tag["status"] != "satisfied"
    assert out_eq_exact_tag["rel_gap"] == pytest.approx(0.20)
    assert "+20.0%" in out_eq_exact_tag["gap_text"]

    half_facts = [
        _mk_fact("g_half", "d1", "tensile_strength", None, 80.0),
        _mk_fact("g_exact", "d2", "tensile_strength", 75.0, 75.0),
    ]
    q_sort = MultiPropertyFilterQuery(
        predicates=[PropertyPredicate(property_name_std="tensile_strength")],
        sort_by="tensile_strength",
        sort_direction="desc",
    )
    ordered = _apply_sort_and_top_n(half_facts, q_sort)
    assert ordered[0].grade_id == "g_exact"

    q_pareto = MultiPropertyFilterQuery(
        predicates=[PropertyPredicate(property_name_std="tensile_strength", comparator="gte", value_si=50.0)],
        compute_pareto=True,
    )
    assert _compute_pareto_grade_ids(half_facts, q_pareto) == ["g_exact"]

    dir_facts = [
        _mk_fact("g1", "d1", "tensile_strength", 200.0, 200.0, condition_extra_json={"direction": " md "}),
        _mk_fact("g2", "d2", "tensile_strength", 150.0, 150.0, condition_extra_json={"direction": "MD"}),
    ]
    assert _compute_pareto_grade_ids(dir_facts, q_pareto) == ["g1"]


def test_w105_04_mode_b_mechanism_and_pareto_screening() -> None:
    for q in (
        "What is the trade-off between tensile strength and elongation at break as fiber loading increases in PC composites?",
        "UL94 阻燃等级如何随试样厚度变化？",
        "厚度单位是什么，MD 与 TD 如何区分？",
    ):
        dec = route_query(q)
        assert dec.mode == "B", (q, dec)

    q_pareto = "筛选拉伸强度与缺口冲击权衡最优的 PA66 牌号"
    dec_p = route_query(q_pareto)
    assert dec_p.mode == "A", dec_p
    parsed_p = parse_structured_query(q_pareto)
    assert parsed_p.compute_pareto is True
    assert {pr.property_name_std for pr in parsed_p.predicates} == {
        "tensile_strength",
        "notched_impact_kj_m2",
    }
