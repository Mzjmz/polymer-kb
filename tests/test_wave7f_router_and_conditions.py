"""Wave 7F tests: router synonym merging, standard compatibility, and predicate deduplication."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from polymer_kb.query.models import MultiPropertyFilterQuery, PropertyPredicate
from polymer_kb.query.router import (
    _dedupe_predicates,
    _find_properties,
    dashscope_structured_query_parser,
    parse_structured_query,
)


def test_ul94_bilingual_synonym_merges_to_single_predicate() -> None:
    for query in (
        "列出阻燃等级为 UL94 V-0 的 PC 牌号",
        "阻燃等级 (UL94) V-0 的 PC 牌号",
        "阻燃等级（UL 94）V-0 的 PC 牌号",
        "UL94 阻燃等级 V-0 的 PC 牌号",
        "UL94 flame rating V-0 PC grades",
    ):
        parsed = parse_structured_query(query)
        assert parsed.polymer_family == "PC", query
        assert len(parsed.predicates) == 1, query
        pred = parsed.predicates[0]
        assert pred.property_name_std == "ul94_rating", query
        assert pred.enum_value_std == "V-0", query
        assert pred.test_standard_family == "UL 94", query


def test_bilingual_numeric_and_lookup_synonyms_merge_cleanly() -> None:
    hdt_space = parse_structured_query("筛选热变形温度 HDT 高于 200 °C 的 PA66 牌号")
    assert hdt_space.polymer_family == "PA66"
    assert len(hdt_space.predicates) == 1
    assert hdt_space.predicates[0].property_name_std == "hdt"
    assert hdt_space.predicates[0].comparator == "gt"
    assert hdt_space.predicates[0].value_si == pytest.approx(200.0)

    hdt_paren = parse_structured_query("筛选热变形温度 (HDT) 高于 200 °C 的 PA66 牌号")
    assert hdt_paren.polymer_family == "PA66"
    assert len(hdt_paren.predicates) == 1
    assert hdt_paren.predicates[0].property_name_std == "hdt"
    assert hdt_paren.predicates[0].comparator == "gt"
    assert hdt_paren.predicates[0].value_si == pytest.approx(200.0)

    hdt_en = parse_structured_query("heat deflection temperature (HDT) >= 200 °C for PA66")
    assert hdt_en.polymer_family == "PA66"
    assert len(hdt_en.predicates) == 1
    assert hdt_en.predicates[0].property_name_std == "hdt"
    assert hdt_en.predicates[0].comparator == "gte"
    assert hdt_en.predicates[0].value_si == pytest.approx(200.0)

    tg_zh = parse_structured_query("查询玻璃化转变温度 Tg 大于 140 °C 的 PC 牌号")
    assert tg_zh.polymer_family == "PC"
    assert len(tg_zh.predicates) == 1
    assert tg_zh.predicates[0].property_name_std == "glass_transition_temp"
    assert tg_zh.predicates[0].comparator == "gt"
    assert tg_zh.predicates[0].value_si == pytest.approx(140.0)

    tg_en = parse_structured_query("glass transition temperature (Tg) > 140 °C")
    assert len(tg_en.predicates) == 1
    assert tg_en.predicates[0].property_name_std == "glass_transition_temp"
    assert tg_en.predicates[0].comparator == "gt"
    assert tg_en.predicates[0].value_si == pytest.approx(140.0)

    hdt_lookup = parse_structured_query("Zytel 70G33L 的热变形温度 HDT 是多少？")
    assert hdt_lookup.grade == "Zytel 70G33L"
    assert len(hdt_lookup.predicates) == 1
    assert hdt_lookup.predicates[0].property_name_std == "hdt"

    cte_lookup = parse_structured_query(
        "Zytel 70G33L 的 coefficient of thermal expansion (CTE) 是多少？"
    )
    assert cte_lookup.grade == "Zytel 70G33L"
    assert len(cte_lookup.predicates) == 1
    assert cte_lookup.predicates[0].property_name_std == "cte"


def test_ul94_and_incompatible_standards_do_not_cross_contaminate() -> None:
    tg_and_ul = parse_structured_query("Zytel 70G33L 的玻璃化转变温度 Tg 和阻燃等级 UL94 是多少？")
    assert tg_and_ul.grade == "Zytel 70G33L"
    assert len(tg_and_ul.predicates) == 2
    by_prop = {pred.property_name_std: pred for pred in tg_and_ul.predicates}
    assert by_prop["glass_transition_temp"].test_standard_family is None
    assert by_prop["ul94_rating"].test_standard_family == "UL 94"

    # Shared compatible standard still binds to multiple tensile properties.
    iso527_multi = parse_structured_query("Zytel 70G33L 的 ISO 527 拉伸强度和拉伸模量是多少？")
    assert len(iso527_multi.predicates) == 2
    assert {
        (p.property_name_std, p.test_standard_family) for p in iso527_multi.predicates
    } == {
        ("tensile_strength", "ISO 527"),
        ("tensile_modulus", "ISO 527"),
    }

    # Incompatible standard does not leak onto HDT.
    iso527_hdt = parse_structured_query("Zytel 70G33L 的 ISO 527 拉伸强度和热变形温度是多少？")
    by_prop = {pred.property_name_std: pred for pred in iso527_hdt.predicates}
    assert by_prop["tensile_strength"].test_standard_family == "ISO 527"
    assert by_prop["hdt"].test_standard_family is None


def test_distinct_constraints_and_conditions_are_not_merged() -> None:
    # Two numeric bounds on the same property must both survive.
    bounded = parse_structured_query("筛选干态拉伸强度 >= 150 MPa 且拉伸强度 <= 200 MPa 的 PA66 牌号")
    assert bounded.polymer_family == "PA66"
    assert len(bounded.predicates) == 2
    assert [
        (p.property_name_std, p.comparator, p.value_si, p.condition_state)
        for p in bounded.predicates
    ] == [
        ("tensile_strength", "gte", 150.0, "dry"),
        ("tensile_strength", "lte", 200.0, "dry"),
    ]

    # Dry and conditioned numeric constraints on the same property must both survive.
    dual_cond = parse_structured_query("干态拉伸强度不低于 190 MPa 且湿态拉伸强度不低于 130 MPa")
    assert len(dual_cond.predicates) == 2
    assert [
        (p.property_name_std, p.condition_state, p.comparator, p.value_si)
        for p in dual_cond.predicates
    ] == [
        ("tensile_strength", "dry", "gte", 190.0),
        ("tensile_strength", "conditioned", "gte", 130.0),
    ]

    # Condition-separated same-property mentions must not merge as synonyms.
    assert len(_find_properties("干态拉伸强度和调湿态拉伸强度")) == 2
    assert len(_find_properties("tensile strength (dry) tensile strength (wet)")) == 2

    # Unvalued dual-state lookup keeps condition_state unset (returns both buckets)
    # and deduplicates identical predicates instead of emitting duplicate SQL branches.
    dual_lookup = parse_structured_query("比较 Zytel 70G33L 的干态拉伸强度和调湿态拉伸强度")
    assert dual_lookup.grade == "Zytel 70G33L"
    assert len(dual_lookup.predicates) == 1
    assert dual_lookup.predicates[0].property_name_std == "tensile_strength"
    assert dual_lookup.predicates[0].condition_state is None

    # Different properties never merge.
    two_props = parse_structured_query("Zytel 70G33L 的拉伸强度和弯曲强度是多少？")
    assert [p.property_name_std for p in two_props.predicates] == [
        "tensile_strength",
        "flexural_strength",
    ]


def test_non_adjacent_exact_duplicate_predicate_deduplication() -> None:
    # Non-adjacent duplicate lookup predicates collapse to one while preserving order.
    non_adjacent = parse_structured_query("Zytel 70G33L 的拉伸强度、弯曲强度和拉伸强度是多少？")
    assert [p.property_name_std for p in non_adjacent.predicates] == [
        "tensile_strength",
        "flexural_strength",
    ]

    # Direct helper preserves order and keeps distinct constraints intact.
    p_gte = PropertyPredicate(
        property_name_std="tensile_strength",
        comparator="gte",
        value_si=150.0,
    )
    p_lte = PropertyPredicate(
        property_name_std="tensile_strength",
        comparator="lte",
        value_si=200.0,
    )
    p_gte_dup = PropertyPredicate(
        property_name_std="tensile_strength",
        comparator="gte",
        value_si=150.0,
    )
    deduped = _dedupe_predicates([p_gte, p_lte, p_gte_dup])
    assert deduped == [p_gte, p_lte]


def test_llm_parser_deduplicates_exact_duplicate_predicates() -> None:
    class _FakeClient:
        def extract_structured(self, **_kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(
                parsed_json={
                    "polymer_family": "PC",
                    "predicates": [
                        {
                            "property_name_std": "ul94_rating",
                            "enum_value_std": "V-0",
                            "test_standard_family": "UL 94",
                        },
                        {
                            "property_name_std": "hdt",
                            "comparator": "gt",
                            "value_si": 130.0,
                        },
                        {
                            "property_name_std": "ul94_rating",
                            "enum_value_std": "V-0",
                            "test_standard_family": "UL 94",
                        },
                    ],
                }
            )

    parser = dashscope_structured_query_parser(_FakeClient())  # type: ignore[arg-type]
    parsed = parser("列出阻燃 V-0 且 HDT > 130 °C 的 PC 牌号")
    assert isinstance(parsed, MultiPropertyFilterQuery)
    assert len(parsed.predicates) == 2
    assert [p.property_name_std for p in parsed.predicates] == ["ul94_rating", "hdt"]


def test_missing_standard_families_prevent_cross_leak() -> None:
    iec = parse_structured_query("Zytel 70G33L 的 IEC 62631 体积电阻率和介电常数是多少？")
    by_prop = {p.property_name_std: p for p in iec.predicates}
    assert by_prop["volume_resistivity"].test_standard_family == "IEC 62631"
    assert by_prop["dielectric_constant"].test_standard_family is None

    iso294 = parse_structured_query("Zytel 70G33L 的 ISO 294 成型收缩率和密度是多少？")
    by_prop = {p.property_name_std: p for p in iso294.predicates}
    assert by_prop["mold_shrinkage"].test_standard_family == "ISO 294"
    assert by_prop["density"].test_standard_family is None

    astm955 = parse_structured_query("Zytel 70G33L 的 ASTM D955 成型收缩率和拉伸强度是多少？")
    by_prop = {p.property_name_std: p for p in astm955.predicates}
    assert by_prop["mold_shrinkage"].test_standard_family == "ASTM D955"
    assert by_prop["tensile_strength"].test_standard_family is None


def test_nearest_standard_span_edge_and_clause_boundaries() -> None:
    fwd = parse_structured_query("Zytel 70G33L 的 ISO 527 拉伸强度和 ASTM D638 拉伸强度是多少？")
    assert [
        (p.property_name_std, p.test_standard_family) for p in fwd.predicates
    ] == [
        ("tensile_strength", "ISO 527"),
        ("tensile_strength", "ASTM D638"),
    ]

    rev = parse_structured_query("Zytel 70G33L 的 ASTM D638 拉伸强度和 ISO 527 拉伸强度是多少？")
    assert [
        (p.property_name_std, p.test_standard_family) for p in rev.predicates
    ] == [
        ("tensile_strength", "ASTM D638"),
        ("tensile_strength", "ISO 527"),
    ]

    # Standard owned by clause 1 must not leak into clause 2.
    cross_clause = parse_structured_query("Zytel 70G33L 的拉伸强度为 ISO 527，且拉伸模量为多少")
    by_prop = {p.property_name_std: p for p in cross_clause.predicates}
    assert by_prop["tensile_strength"].test_standard_family == "ISO 527"
    assert by_prop["tensile_modulus"].test_standard_family is None

    # Standard in a clause with no compatible property still applies globally.
    global_std = parse_structured_query("Zytel 70G33L 按 ISO 527，且查询拉伸强度和拉伸模量是多少？")
    assert {
        (p.property_name_std, p.test_standard_family) for p in global_std.predicates
    } == {
        ("tensile_strength", "ISO 527"),
        ("tensile_modulus", "ISO 527"),
    }


def test_newline_does_not_merge_and_negative_zero_deduplicates() -> None:
    assert len(_find_properties("热变形温度\nHDT")) == 2
    assert len(_find_properties("热变形温度\r\nHDT")) == 2
    assert len(_find_properties("热变形温度\tHDT")) == 1

    p_pos = PropertyPredicate(
        property_name_std="glass_transition_temp",
        comparator="gt",
        value_si=0.0,
    )
    p_neg = PropertyPredicate(
        property_name_std="glass_transition_temp",
        comparator="gt",
        value_si=-0.0,
    )
    assert len(_dedupe_predicates([p_pos, p_neg])) == 1
