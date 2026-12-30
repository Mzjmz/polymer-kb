"""Wave 11.5 Slice 2 pure-RAG regression tests: Router, PG-Gate & Linter."""

from __future__ import annotations

import math

import pytest

from polymer_kb.query.answerer import lint_draft_against_passages
from polymer_kb.query.models import (
    CellCitation,
    ConditionEcho,
    GatedPropertyFact,
    MultiPropertyFilterQuery,
    PropertyPredicate,
)
from polymer_kb.query.pg_gate import _compute_pareto_grade_ids, _pareto_condition_key
from polymer_kb.query.router import StructuredParseError, parse_structured_query, route_query


def _make_fact(
    grade_id: str,
    prop: str,
    val: float,
    *,
    temp_c: float | None = None,
    humidity_pct: float | None = None,
    freq_hz: float | None = None,
    specimen_code: str | None = None,
) -> GatedPropertyFact:
    return GatedPropertyFact(
        prop_id=f"{grade_id}_{prop}_{temp_c}_{humidity_pct}_{freq_hz}_{specimen_code}",
        doc_id="doc_1",
        doc_revision="rev1",
        block_id="blk_1",
        grade_id=grade_id,
        canonical_grade=grade_id,
        polymer_family="PA66",
        manufacturer="ACME",
        property_category="mechanical",
        property_name_std=prop,
        property_name_raw=prop,
        value_role="typical",
        raw_value_str=str(val),
        raw_unit="kJ/m2",
        value_relation="eq",
        si_lower=val,
        si_lower_inclusive=True,
        si_upper=val,
        si_upper_inclusive=True,
        is_approximate=False,
        si_unit="kJ/m2",
        enum_value_std=None,
        trust_level="expert_verified",
        review_status="verified",
        scope_tag="public",
        match_certainty="strict_guaranteed",
        predicate_idx=0,
        conditions=ConditionEcho(
            condition_state="dry",
            test_standard_family="ISO_179",
            condition_temp_c=temp_c,
            condition_humidity_pct=humidity_pct,
            condition_frequency_hz=freq_hz,
            specimen_code=specimen_code,
        ),
        citation=CellCitation(
            doc_id="doc_1",
            block_id="blk_1",
            evidence_quote="q",
            evidence_page=1,
        ),
    )


def test_pg_gate_pareto_condition_key_prevents_cross_regime_dominance() -> None:
    g_a_23 = _make_fact(
        "G_A", "notched_impact_kj_m2", 15.0, temp_c=23.0, freq_hz=1000.0, specimen_code="1A"
    )
    g_b_m40 = _make_fact(
        "G_B", "notched_impact_kj_m2", 8.0, temp_c=-40.0, freq_hz=1000.0, specimen_code="1A"
    )
    g_b_1mhz = _make_fact(
        "G_B", "notched_impact_kj_m2", 8.0, temp_c=23.0, freq_hz=1_000_000.0, specimen_code="1A"
    )
    g_b_1b = _make_fact(
        "G_B", "notched_impact_kj_m2", 8.0, temp_c=23.0, freq_hz=1000.0, specimen_code="1B"
    )
    g_b_hum = _make_fact(
        "G_B",
        "notched_impact_kj_m2",
        8.0,
        temp_c=23.0,
        humidity_pct=50.0,
        freq_hz=1000.0,
        specimen_code="1A",
    )

    k_a = _pareto_condition_key(g_a_23)
    assert k_a != _pareto_condition_key(g_b_m40)
    assert k_a != _pareto_condition_key(g_b_1mhz)
    assert k_a != _pareto_condition_key(g_b_1b)
    assert k_a != _pareto_condition_key(g_b_hum)

    q = MultiPropertyFilterQuery(
        polymer_family="PA66",
        predicates=[
            PropertyPredicate(
                property_name_std="notched_impact_kj_m2",
                comparator="gte",
                value_si=5.0,
            ),
            PropertyPredicate(
                property_name_std="tensile_strength",
                comparator="gte",
                value_si=50.0,
            ),
        ],
        compute_pareto=True,
    )
    assert _compute_pareto_grade_ids([g_a_23, g_b_m40], q) == ["G_A", "G_B"]


@pytest.mark.parametrize(
    "query",
    [
        "聚氯乙烯 拉伸强度 >= 50 MPa",
        "聚苯乙烯 拉伸强度 >= 40 MPa",
        "PEKK 熔点 >= 330 °C",
        "PEK 玻璃化转变温度 >= 150 °C",
        "PPO 热变形温度 >= 180 °C",
        "PPE 拉伸强度 >= 60 MPa",
        "SAN 拉伸模量 >= 3 GPa",
        "ASA 热变形温度 >= 90 °C",
        "SBS 断裂伸长率 >= 500%",
        "SEBS 拉伸强度 >= 10 MPa",
        "EPDM 断裂伸长率 >= 200%",
        "PA610 拉伸强度 >= 60 MPa",
        "PA66 或 PEKK 拉伸强度 >= 150 MPa",
        "聚碳酸酯或聚氯乙烯拉伸强度 >= 60 MPa",
    ],
)
def test_router_chinese_and_mixed_unsupported_families_fail_closed(query: str) -> None:
    with pytest.raises(StructuredParseError, match="unsupported_polymer_family"):
        parse_structured_query(query)


def test_router_mode_b_range_and_span_fixes() -> None:
    c_query = "筛选干态拉伸强度 >= 150 MPa 的 PA66 牌号，并解释 PETG 和 PPS 的增韧机理？"
    assert route_query(c_query).mode == "C"
    parsed_c = parse_structured_query(c_query)
    assert parsed_c.polymer_family == "PA66"

    assert route_query("为什么阻燃剂 wt% 范围不同会影响阻燃机理？").mode == "B"
    assert route_query("请解释加工温度范围对 PA66 结晶行为的影响机理").mode == "B"

    long_span_q = "UL94 阻燃等级如何随试样厚度（0.8 mm、1.6 mm、3.0 mm）变化？"
    decision = route_query(long_span_q)
    assert decision.has_mechanism_intent is True
    assert decision.mode == "B"


def test_answerer_linter_extended_units_and_10x_scale_mismatch() -> None:
    passages_stress = [
        {"doc_id": "d1", "block_id": "b1", "page_no": 1, "body_text": "Tensile strength is 50 MPa."}
    ]
    alerts_10x = lint_draft_against_passages("拉伸强度为 500 MPa [d1|b1|p.1]。", passages_stress)
    assert any("CRITICAL unit scale mismatch" in a for a in alerts_10x)

    passages_temp = [
        {"doc_id": "d3", "block_id": "b3", "page_no": 1, "body_text": "Tested at 23 °C."}
    ]
    alerts_temp = lint_draft_against_passages("加工温度为 230 °C [d3|b3|p.1]。", passages_temp)
    assert not any("CRITICAL unit scale mismatch" in a for a in alerts_temp)

    passages_units = [
        {
            "doc_id": "d2",
            "block_id": "b2",
            "page_no": 2,
            "body_text": (
                "Tested at 23 °C (73.4 °F, 296.15 K), stress 1000 psi (6.89 MPa), "
                "5 phr stabilizer, CTE 50 ppm/K, resistivity 1e14 Ohm*cm, "
                "screw speed 300 rpm, feed rate 15 kg/h."
            ),
        }
    ]
    draft_ok = (
        "测试温度 296.15 K（73.4 °F，23 ℃），应力 6.89 MPa（1000 psi），"
        "稳定剂 5 phr，CTE 50 ppm/K，电阻率 1e14 Ω·cm，转速 300 rpm，喂料 15 kg/h [d2|b2|p.2]。"
    )
    alerts_ok = lint_draft_against_passages(draft_ok, passages_units)
    assert not any("CRITICAL" in a for a in alerts_ok)
    assert math.isclose(1000.0 * 6894.757293168 / 1e6, 6.894757293168, rel_tol=1e-6)
