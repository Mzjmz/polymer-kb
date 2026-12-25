"""Wave 8 tests: Mode C prefix isolation, cross-clause conditions, and repeated-unit ranges."""

from __future__ import annotations

import pytest

from polymer_kb.query import router
from polymer_kb.query.models import MultiPropertyFilterQuery, PropertyPredicate
from polymer_kb.query.router import (
    StructuredParseError,
    _find_betweens,
    extract_structured_filter_prefix,
    parse_structured_query,
    route_query,
)


def test_extract_structured_filter_prefix_exported() -> None:
    assert "extract_structured_filter_prefix" in router.__all__


def test_reproduced_live_mode_c_query_with_thickness_and_mechanism_range() -> None:
    query = (
        "筛选 UL94 阻燃等级为 V-0 且厚度为 1.6 mm 的 PC 牌号，"
        "并解释为什么 Spartium junceum 天然纤维添加量在 10% 到 15% 时"
        "能显著提升聚碳酸酯的拉伸强度和刚度"
    )
    decision = route_query(query)
    assert decision.mode == "C"
    assert decision.triggered_mode_a is True
    assert decision.has_mechanism_intent is True

    prefix = extract_structured_filter_prefix(query)
    assert prefix == "筛选 UL94 阻燃等级为 V-0 且厚度为 1.6 mm 的 PC 牌号"

    parsed = parse_structured_query(query)
    assert parsed.polymer_family == "PC"
    assert len(parsed.predicates) == 1
    pred = parsed.predicates[0]
    assert pred.property_name_std == "ul94_rating"
    assert pred.enum_value_std == "V-0"
    assert pred.condition_thickness_mm == pytest.approx(1.6)
    assert pred.test_standard_family == "UL 94"


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (
            "筛选 UL94 V-0 的 PC 牌号，并解释阻燃机理",
            "筛选 UL94 V-0 的 PC 牌号",
        ),
        (
            "筛选 UL94 V-0 的 PC 牌号,并解释阻燃机理",
            "筛选 UL94 V-0 的 PC 牌号",
        ),
        (
            "筛选 UL94 V-0 的 PC 牌号，并说明阻燃机理",
            "筛选 UL94 V-0 的 PC 牌号",
        ),
        (
            "筛选 UL94 V-0 的 PC 牌号，并阐明阻燃机理",
            "筛选 UL94 V-0 的 PC 牌号",
        ),
        (
            "筛选 UL94 V-0 的 PC 牌号并解释阻燃机理",
            "筛选 UL94 V-0 的 PC 牌号",
        ),
        (
            "筛选 UL94 V-0 的 PC 牌号并说明阻燃机理",
            "筛选 UL94 V-0 的 PC 牌号",
        ),
        (
            "筛选 UL94 V-0 的 PC 牌号并阐明阻燃机理",
            "筛选 UL94 V-0 的 PC 牌号",
        ),
        (
            "筛选 UL94 V-0 的 PC 牌号，同时解释阻燃机理",
            "筛选 UL94 V-0 的 PC 牌号",
        ),
        (
            "筛选 UL94 V-0 的 PC 牌号，同时说明阻燃机理",
            "筛选 UL94 V-0 的 PC 牌号",
        ),
        (
            "筛选 UL94 V-0 的 PC 牌号，同时阐明阻燃机理",
            "筛选 UL94 V-0 的 PC 牌号",
        ),
        (
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号，为什么玻纤增强有效？",
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号",
        ),
        (
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号，为何需要退火？",
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号",
        ),
        (
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号，如何提升结晶度？",
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号",
        ),
        (
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号。为什么会提升刚度？",
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号",
        ),
        (
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号？并解释原因",
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号",
        ),
        (
            "Filter PA66 grades with tensile strength >= 150 MPa, and explain sizing",
            "Filter PA66 grades with tensile strength >= 150 MPa",
        ),
        (
            "Filter PA66 grades with tensile strength >= 150 MPa, and describe the interface",
            "Filter PA66 grades with tensile strength >= 150 MPa",
        ),
        (
            "Filter PA66 grades with tensile strength >= 150 MPa, and clarify the trend",
            "Filter PA66 grades with tensile strength >= 150 MPa",
        ),
        (
            "Filter PA66 grades with tensile strength >= 150 MPa, and discuss degradation",
            "Filter PA66 grades with tensile strength >= 150 MPa",
        ),
        (
            "Filter PA66 grades with tensile strength >= 150 MPa, and why GF works",
            "Filter PA66 grades with tensile strength >= 150 MPa",
        ),
        (
            "Filter PA66 grades with tensile strength >= 150 MPa, and how GF aligns",
            "Filter PA66 grades with tensile strength >= 150 MPa",
        ),
        (
            "Filter PA66 grades with tensile strength >= 150 MPa; explain why sizing helps",
            "Filter PA66 grades with tensile strength >= 150 MPa",
        ),
        (
            "Filter PA66 grades with tensile strength >= 150 MPa; why does GF help?",
            "Filter PA66 grades with tensile strength >= 150 MPa",
        ),
        (
            "Filter PA66 grades with tensile strength >= 150 MPa; how does annealing help?",
            "Filter PA66 grades with tensile strength >= 150 MPa",
        ),
        (
            "Filter PA66 grades with tensile strength >= 150 MPa. Explain the mechanism.",
            "Filter PA66 grades with tensile strength >= 150 MPa",
        ),
        (
            "Filter PA66 grades with tensile strength >= 150 MPa. Why does it increase?",
            "Filter PA66 grades with tensile strength >= 150 MPa",
        ),
        (
            "Filter PA66 grades with tensile strength >= 150 MPa. How does it work?",
            "Filter PA66 grades with tensile strength >= 150 MPa",
        ),
        (
            "筛选 UL94 阻燃等级为 V-0 且厚度为 1.6 mm 的 PC 牌号，请解释为什么 Spartium junceum 天然纤维添加量在 10% 到 15% 时能显著提升聚碳酸酯的拉伸强度和刚度",
            "筛选 UL94 阻燃等级为 V-0 且厚度为 1.6 mm 的 PC 牌号",
        ),
        (
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号，并请解释原因",
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号",
        ),
        (
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号，请说明原因",
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号",
        ),
        (
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号，请阐明原因",
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号",
        ),
        (
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号，并请说明原因",
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号",
        ),
        (
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号，并请阐明原因",
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号",
        ),
        (
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号，同时请解释原因",
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号",
        ),
        (
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号且解释为什么聚碳酸酯添加量在 10% 到 15% 时提升刚度",
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号",
        ),
        (
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号且说明原因",
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号",
        ),
        (
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号且阐明原因",
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号",
        ),
        (
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号且请解释原因",
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号",
        ),
        (
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号且请说明原因",
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号",
        ),
        (
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号且请阐明原因",
            "筛选拉伸强度 >= 150 MPa 的 PA66 牌号",
        ),
        (
            "Filter PA66 grades with tensile strength >= 150 MPa, please explain why",
            "Filter PA66 grades with tensile strength >= 150 MPa",
        ),
        (
            "Filter PA66 grades with tensile strength >= 150 MPa, please describe why",
            "Filter PA66 grades with tensile strength >= 150 MPa",
        ),
        (
            "Filter PA66 grades with tensile strength >= 150 MPa, please clarify why",
            "Filter PA66 grades with tensile strength >= 150 MPa",
        ),
        (
            "Filter PA66 grades with tensile strength >= 150 MPa, please discuss why",
            "Filter PA66 grades with tensile strength >= 150 MPa",
        ),
        (
            "Filter PA66 grades with tensile strength >= 150 MPa, and please explain why",
            "Filter PA66 grades with tensile strength >= 150 MPa",
        ),
        (
            "Filter PA66 grades with tensile strength >= 150 MPa and please explain why",
            "Filter PA66 grades with tensile strength >= 150 MPa",
        ),
    ],
)
def test_extract_prefix_filter_first_markers(query: str, expected: str) -> None:
    assert extract_structured_filter_prefix(query) == expected


def test_extract_prefix_mechanism_first_compound_queries() -> None:
    zh = "请解释为什么 PA66 需要玻纤增强，并筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号"
    assert extract_structured_filter_prefix(zh) == "筛选干态拉伸强度不低于 150 MPa 的 PA66 牌号"
    parsed_zh = parse_structured_query(zh)
    assert parsed_zh.polymer_family == "PA66"
    assert len(parsed_zh.predicates) == 1
    assert parsed_zh.predicates[0].property_name_std == "tensile_strength"
    assert parsed_zh.predicates[0].comparator == "gte"
    assert parsed_zh.predicates[0].value_si == pytest.approx(150.0)
    assert parsed_zh.predicates[0].condition_state == "dry"

    en = "Explain why GF strengthens PA66, and filter PA66 grades with tensile strength >= 150 MPa"
    assert (
        extract_structured_filter_prefix(en)
        == "filter PA66 grades with tensile strength >= 150 MPa"
    )
    parsed_en = parse_structured_query(en)
    assert parsed_en.polymer_family == "PA66"
    assert parsed_en.predicates[0].property_name_std == "tensile_strength"
    assert parsed_en.predicates[0].comparator == "gte"
    assert parsed_en.predicates[0].value_si == pytest.approx(150.0)

    sandwiched = (
        "Explain why GF strengthens PA66, "
        "and filter PA66 grades with tensile strength >= 150 MPa, "
        "and discuss fiber sizing"
    )
    assert (
        extract_structured_filter_prefix(sandwiched)
        == "filter PA66 grades with tensile strength >= 150 MPa"
    )


def test_extract_prefix_guards_do_not_strip_blindly() -> None:
    no_cue = "你好，并解释为什么 PA66 吸水会变软"
    assert extract_structured_filter_prefix(no_cue) == no_cue

    pure_mech = "为什么 PA66 需要退火，并说明原因"
    assert extract_structured_filter_prefix(pure_mech) == pure_mech

    pure_mech_with_qty = "解释为什么拉伸强度 >= 150 MPa 的 PA66 需要退火，并说明原因"
    assert extract_structured_filter_prefix(pure_mech_with_qty) == pure_mech_with_qty

    no_marker = "为什么未知指标 >= 150 MPa"
    assert extract_structured_filter_prefix(no_marker) == no_marker

    dual_filter = "筛选拉伸强度 >= 150 MPa 的 PA66 牌号，并推荐热变形温度 > 200 °C 的牌号"
    assert extract_structured_filter_prefix(dual_filter) == dual_filter


def test_mode_c_fail_closed_and_mechanism_family_isolation() -> None:
    with pytest.raises(StructuredParseError, match="unsupported_polymer_family"):
        parse_structured_query("筛选 PVC 拉伸强度 >= 50 MPa 的牌号，并解释增塑机理")

    with pytest.raises(StructuredParseError, match="structured_parse_failed"):
        parse_structured_query("筛选 残炭率 >= 30% 的 PC 牌号，并解释阻燃机理")

    # Unsupported/different family in mechanism clause must not pollute prefix parse.
    pla_mech = parse_structured_query(
        "筛选 UL94 阻燃等级为 V-0 的 PC 牌号，并解释聚乳酸为什么会水热降解"
    )
    assert pla_mech.polymer_family == "PC"
    assert len(pla_mech.predicates) == 1
    assert pla_mech.predicates[0].property_name_std == "ul94_rating"
    assert pla_mech.predicates[0].enum_value_std == "V-0"

    pc_mech = parse_structured_query(
        "筛选 PA66 拉伸强度 >= 150 MPa 的牌号，并解释与 PC 相比为什么更耐热"
    )
    assert pc_mech.polymer_family == "PA66"
    assert pc_mech.predicates[0].property_name_std == "tensile_strength"
    assert pc_mech.predicates[0].value_si == pytest.approx(150.0)

    # Pure Mode A stays strictly fail-closed.
    with pytest.raises(StructuredParseError, match="unsupported_polymer_family"):
        parse_structured_query("筛选 PVC 拉伸强度 >= 50 MPa 的牌号")
    with pytest.raises(StructuredParseError, match="structured_parse_failed"):
        parse_structured_query("筛选 残炭率 >= 30% 的 PC 牌号")

    # LLM fallback receives the isolated Mode C candidate.
    seen: list[str] = []

    def spy_llm(text: str) -> MultiPropertyFilterQuery | None:
        seen.append(text)
        return MultiPropertyFilterQuery(
            polymer_family="PC",
            predicates=[PropertyPredicate(property_name_std="ul94_rating", enum_value_std="V-0")],
        )

    parse_structured_query(
        "筛选 残炭率 >= 30% 的 PC 牌号，并解释阻燃机理",
        llm_parser=spy_llm,
    )
    assert seen == ["筛选 残炭率 >= 30% 的 PC 牌号"]


def test_cross_clause_condition_binding_trailing_and_leading() -> None:
    trailing_eq_word = parse_structured_query(
        "筛选 UL94 阻燃等级为 V-0 且厚度为 1.6 mm 的 PC 牌号"
    )
    assert trailing_eq_word.predicates[0].condition_thickness_mm == pytest.approx(1.6)

    trailing_eq_sym = parse_structured_query(
        "筛选 UL94 阻燃等级为 V-0 且厚度 = 1.6 mm 的 PC 牌号"
    )
    assert trailing_eq_sym.predicates[0].condition_thickness_mm == pytest.approx(1.6)

    leading_thickness = parse_structured_query(
        "厚度为 1.6 mm 且 UL94 阻燃等级为 V-0 的 PC 牌号"
    )
    assert leading_thickness.predicates[0].condition_thickness_mm == pytest.approx(1.6)

    trailing_freq = parse_structured_query(
        "筛选拉伸强度 >= 150 MPa 且频率为 1 MHz 的 PA66 牌号"
    )
    assert trailing_freq.predicates[0].condition_frequency_hz == pytest.approx(1_000_000.0)

    trailing_temp_zh = parse_structured_query(
        "筛选拉伸强度 >= 150 MPa 且测试温度为 23 °C 的 PA66 牌号"
    )
    assert trailing_temp_zh.predicates[0].condition_temp_c == pytest.approx(23.0)

    trailing_temp_en = parse_structured_query(
        "Filter PA66 grades with tensile strength >= 150 MPa and at 23 °C"
    )
    assert trailing_temp_en.predicates[0].condition_temp_c == pytest.approx(23.0)

    trailing_temp_at = parse_structured_query(
        "Filter PA66 grades with tensile strength >= 150 MPa and @ 80 °C"
    )
    assert trailing_temp_at.predicates[0].condition_temp_c == pytest.approx(80.0)

    trailing_load_zh = parse_structured_query(
        "筛选 HDT > 200 °C 且弯曲载荷为 1.8 MPa 的 PA66 牌号"
    )
    assert trailing_load_zh.predicates[0].condition_load_mpa == pytest.approx(1.8)

    trailing_load_en = parse_structured_query(
        "Filter PA66 grades with HDT > 200 °C and load 1.8 MPa"
    )
    assert trailing_load_en.predicates[0].condition_load_mpa == pytest.approx(1.8)

    # Multiple trailing orphan conditions bind to the preceding property clause.
    multi_cond = parse_structured_query(
        "筛选拉伸强度 >= 150 MPa 且厚度为 1.6 mm 且温度为 23 °C 的 PA66 牌号"
    )
    assert multi_cond.predicates[0].condition_thickness_mm == pytest.approx(1.6)
    assert multi_cond.predicates[0].condition_temp_c == pytest.approx(23.0)

    # Repeated identical condition does not conflict.
    same_cond = parse_structured_query(
        "UL94 V-0 1.6 mm 且厚度为 1.6 mm 的 PC 牌号"
    )
    assert same_cond.predicates[0].condition_thickness_mm == pytest.approx(1.6)


@pytest.mark.parametrize(
    "query",
    [
        # Conflicting orphan condition.
        "UL94 V-0 0.8 mm 且厚度为 1.6 mm 的 PC 牌号",
        # Inequality comparator in orphan clause.
        "筛选 UL94 V-0 且厚度 >= 1.6 mm 的 PC 牌号",
        "筛选拉伸强度 >= 150 MPa 且温度 > 23 °C 的 PA66 牌号",
        # Bare temp / bare stress without condition cue.
        "筛选拉伸强度 >= 150 MPa 且 23 °C 的 PA66 牌号",
        "筛选拉伸强度 >= 150 MPa 且 1.8 MPa 的 PA66 牌号",
        # Non-condition kinds.
        "筛选 UL94 V-0 且 30% 的 PC 牌号",
        "筛选 UL94 V-0 且 残炭率 >= 30% 的 PC 牌号",
        "筛选 UL94 V-0 且 1.2 g/cm³ 的 PC 牌号",
        # Orphan condition with no properties anywhere.
        "厚度为 1.6 mm 的 PC 牌号",
        # Negation and inequality suffixes.
        "筛选 UL94 V-0 且厚度 != 1.6 mm 的 PC 牌号",
        "筛选 UL94 V-0 且厚度 ≠ 1.6 mm 的 PC 牌号",
        "筛选 UL94 V-0 且厚度不等于 1.6 mm 的 PC 牌号",
        "筛选 UL94 V-0 且厚度为 1.6 mm 以上 的 PC 牌号",
        "筛选 UL94 V-0 且厚度为 1.6 mm 以下 的 PC 牌号",
        "Filter PC grades with UL94 V-0 and thickness 1.6 mm or more",
        "Filter PC grades with UL94 V-0 and thickness not equal to 1.6 mm",
        # Conflicting or missing dimension cue for length.
        "筛选 UL94 V-0 且纤维长度 0.5 mm 的 PC 牌号",
        "筛选 UL94 V-0 且直径 1.6 mm 的 PC 牌号",
        "筛选 UL94 V-0 且 1.6 mm 的 PC 牌号",
        # Bare frequency without cue / conflicting cue.
        "筛选 UL94 V-0 且 1 MHz 的 PC 牌号",
        "筛选 UL94 V-0 且超声频率 40 kHz 的 PC 牌号",
        # Process/conditioning verbs for temp.
        "筛选拉伸强度 >= 150 MPa 且在 80 °C 干燥的 PA66 牌号",
        "Filter PA66 grades with tensile strength >= 150 MPa and annealed at 120 °C",
    ],
)
def test_orphan_condition_fail_closed_cases(query: str) -> None:
    with pytest.raises(StructuredParseError, match="structured_parse_failed"):
        parse_structured_query(query)


def test_p1_1_polite_and_conjunction_mode_c_full_parse() -> None:
    pc_query = (
        "筛选 UL94 阻燃等级为 V-0 且厚度为 1.6 mm 的 PC 牌号，"
        "请解释为什么 Spartium junceum 天然纤维添加量在 10% 到 15% 时"
        "能显著提升聚碳酸酯的拉伸强度和刚度"
    )
    pc = parse_structured_query(pc_query)
    assert pc.polymer_family == "PC"
    assert len(pc.predicates) == 1
    assert pc.predicates[0].property_name_std == "ul94_rating"
    assert pc.predicates[0].enum_value_std == "V-0"
    assert pc.predicates[0].condition_thickness_mm == pytest.approx(1.6)

    pa66_query = (
        "筛选拉伸强度 >= 150 MPa 的 PA66 牌号"
        "且解释为什么聚碳酸酯添加量在 10% 到 15% 时提升刚度"
    )
    pa66 = parse_structured_query(pa66_query)
    assert pa66.polymer_family == "PA66"
    assert len(pa66.predicates) == 1
    assert pa66.predicates[0].property_name_std == "tensile_strength"
    assert pa66.predicates[0].comparator == "gte"
    assert pa66.predicates[0].value_si == pytest.approx(150.0)


def test_orphan_condition_semantic_target_binding() -> None:
    # load_mpa prefers hdt over closer tensile_strength.
    load_parsed = parse_structured_query(
        "筛选 HDT > 200 °C 且拉伸强度 >= 150 MPa 且载荷为 1.8 MPa 的 PA66 牌号"
    )
    by_prop = {pred.property_name_std: pred for pred in load_parsed.predicates}
    assert by_prop["hdt"].condition_load_mpa == pytest.approx(1.8)
    assert by_prop["tensile_strength"].condition_load_mpa is None

    # thickness_mm prefers ul94_rating / impact over closer tensile_strength.
    thick_parsed = parse_structured_query(
        "筛选 UL94 V-0 且拉伸强度 >= 150 MPa 且厚度为 1.6 mm 的 PC 牌号"
    )
    by_prop = {pred.property_name_std: pred for pred in thick_parsed.predicates}
    assert by_prop["ul94_rating"].condition_thickness_mm == pytest.approx(1.6)
    assert by_prop["tensile_strength"].condition_thickness_mm is None

    # frequency_hz prefers dielectric_constant over closer tensile_strength.
    freq_parsed = parse_structured_query(
        "Zytel 70G33L 的介电常数是多少且拉伸强度是多少且频率为 1 MHz"
    )
    by_prop = {pred.property_name_std: pred for pred in freq_parsed.predicates}
    assert by_prop["dielectric_constant"].condition_frequency_hz == pytest.approx(1_000_000.0)
    assert by_prop["tensile_strength"].condition_frequency_hz is None

    # Dielectric context with "at" / "在" works for frequency.
    freq_at = parse_structured_query(
        "Filter PA66 grades with tensile strength >= 150 MPa and at 1 MHz"
    )
    assert freq_at.predicates[0].condition_frequency_hz == pytest.approx(1_000_000.0)


def test_range_regex_repeated_units_and_mismatch_rejection() -> None:
    pct = _find_betweens("天然纤维添加量在 10% 到 15% 时")
    assert len(pct) == 1
    assert (pct[0].left_text, pct[0].right_text, pct[0].unit, pct[0].kind) == (
        "10",
        "15",
        "%",
        "percent",
    )

    stress = _find_betweens("100 MPa 至 150 MPa")
    assert len(stress) == 1
    assert (stress[0].left_text, stress[0].right_text, stress[0].unit, stress[0].kind) == (
        "100",
        "150",
        "MPa",
        "stress",
    )

    temp = _find_betweens("150 °C ~ 200 °C")
    assert len(temp) == 1
    assert (temp[0].left_text, temp[0].right_text, temp[0].unit, temp[0].kind) == (
        "150",
        "200",
        "°C",
        "temp",
    )

    equiv_temp = _find_betweens("150℃～200°C")
    assert len(equiv_temp) == 1
    assert equiv_temp[0].kind == "temp"

    single_unit = _find_betweens("100 到 150 MPa")
    assert len(single_unit) == 1
    assert (single_unit[0].left_text, single_unit[0].right_text, single_unit[0].unit) == (
        "100",
        "150",
        "MPa",
    )

    assert _find_betweens("100 MPa 到 200 °C") == []
    assert _find_betweens("100 GPa 到 150 MPa") == []

    parsed = parse_structured_query("筛选拉伸强度在 100 MPa 到 150 MPa 的 PA66 牌号")
    assert parsed.polymer_family == "PA66"
    pred = parsed.predicates[0]
    assert pred.property_name_std == "tensile_strength"
    assert pred.comparator == "between"
    assert pred.value_si_min == pytest.approx(100.0)
    assert pred.value_si_max == pytest.approx(150.0)
