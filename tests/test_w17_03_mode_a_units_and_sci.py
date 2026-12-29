"""W17-03 tests: Mode A compound SI unit immunity and scientific notation parsing."""

from __future__ import annotations

import math

import pytest

from polymer_kb.domain.identity import (
    extract_exact_tokens,
    extract_grade_model_tokens,
    extract_search_exact_tokens,
)
from polymer_kb.query.router import (
    StructuredParseError,
    _find_grades,
    parse_structured_query,
    route_query,
)


@pytest.mark.parametrize(
    ("query", "expected_family", "expected_prop", "expected_comp", "expected_val"),
    [
        ("密度 <= 1.0 g/cm3 的 PP 牌号", "PP", "density", "lte", 1.0),
        ("密度 <= 1.0 g/cm³ 的 PP 牌号", "PP", "density", "lte", 1.0),
        ("密度 <= 1000 kg/m3 的 PP 牌号", "PP", "density", "lte", 1.0),
        ("密度 <= 1000 kg/m³ 的 PP 牌号", "PP", "density", "lte", 1.0),
        ("密度 <= 1.05 g/cc 的 PP 牌号", "PP", "density", "lte", 1.05),
        ("缺口冲击强度 >= 10 kJ/m2 的 PC 牌号", "PC", "notched_impact_kj_m2", "gte", 10.0),
        ("缺口冲击强度 >= 10 kJ/m² 的 PC 牌号", "PC", "notched_impact_kj_m2", "gte", 10.0),
        ("缺口冲击强度 >= 10000 J/m2 的 PC 牌号", "PC", "notched_impact_kj_m2", "gte", 10.0),
        ("熔指 >= 10 g/10min 的 PP 牌号", "PP", "melt_flow_rate", "gte", 10.0),
        ("熔指 >= 10 g/10 min 的 PP 牌号", "PP", "melt_flow_rate", "gte", 10.0),
        ("熔指 >= 12 dg/min 的 PP 牌号", "PP", "melt_flow_rate", "gte", 12.0),
    ],
)
def test_compound_si_units_never_misclassified_as_grade(
    query: str,
    expected_family: str,
    expected_prop: str,
    expected_comp: str,
    expected_val: float,
) -> None:
    decision = route_query(query)
    assert decision.mode == "A"
    assert "value_with_unit_or_enum" in decision.trigger_reasons
    assert "grade_filter_or_lookup" not in decision.trigger_reasons

    parsed = parse_structured_query(query)
    assert parsed.polymer_family == expected_family
    assert parsed.grade is None
    assert parsed.grades is None
    assert len(parsed.predicates) == 1
    pred = parsed.predicates[0]
    assert pred.property_name_std == expected_prop
    assert pred.comparator == expected_comp
    assert pred.value_si is not None
    assert math.isclose(pred.value_si, expected_val, rel_tol=1e-6, abs_tol=1e-9)


@pytest.mark.parametrize(
    ("query", "expected_val"),
    [
        ("体积电阻率 >= 1e14 Ohm*cm 的 PEI 牌号", 1e14),
        ("体积电阻率 >= 1.5e15 Ω·cm 的 PEI 牌号", 1.5e15),
        ("体积电阻率 >= 10^14 Ohm-cm 的 PEI 牌号", 1e14),
        ("体积电阻率 >= 1×10^14 Ohm*cm 的 PEI 牌号", 1e14),
        ("体积电阻率 >= 1*10^14 Ohm*cm 的 PEI 牌号", 1e14),
        ("体积电阻率 >= 1x10^{14} Ohm*cm 的 PEI 牌号", 1e14),
        ("体积电阻率 >= 10¹⁴ Ohm-cm 的 PEI 牌号", 1e14),
        ("体积电阻率 >= 1E+14 Ω·cm 的 PEI 牌号", 1e14),
        ("体积电阻率 >= 10^12 Ω·m 的 PEI 牌号", 1e14),
        ("体积电阻率 >= 1.5e15 Ohm·cm 的 PEI 牌号", 1.5e15),
        ("体积电阻率 >= 10^14 Ω·cm 的 PEI 牌号", 1e14),
    ],
)
def test_scientific_notation_volume_resistivity_queries(
    query: str,
    expected_val: float,
) -> None:
    decision = route_query(query)
    assert decision.mode == "A"
    assert "value_with_unit_or_enum" in decision.trigger_reasons
    assert "grade_filter_or_lookup" not in decision.trigger_reasons

    parsed = parse_structured_query(query)
    assert parsed.polymer_family == "PEI"
    assert parsed.grade is None
    assert parsed.grades is None
    assert len(parsed.predicates) == 1
    pred = parsed.predicates[0]
    assert pred.property_name_std == "volume_resistivity"
    assert pred.comparator == "gte"
    assert pred.value_si is not None
    assert math.isclose(pred.value_si, expected_val, rel_tol=1e-6)


@pytest.mark.parametrize(
    "query",
    [
        "体积电阻率 1e13 ~ 1e15 Ohm*cm 的 PEI 牌号",
        "体积电阻率 10^13 ~ 10^15 Ω·cm 的 PEI 牌号",
        "PEI grades with volume resistivity between 1e13 and 1e15 Ohm*cm",
        "PEI grades with volume resistivity between 1×10^13 and 1×10^15 Ω·cm",
    ],
)
def test_scientific_notation_range_queries(query: str) -> None:
    decision = route_query(query)
    assert decision.mode == "A"
    assert "value_with_unit_or_enum" in decision.trigger_reasons

    parsed = parse_structured_query(query)
    assert parsed.polymer_family == "PEI"
    assert parsed.grade is None
    assert parsed.grades is None
    assert len(parsed.predicates) == 1
    pred = parsed.predicates[0]
    assert pred.property_name_std == "volume_resistivity"
    assert pred.comparator == "between"
    assert pred.value_si_min is not None and math.isclose(pred.value_si_min, 1e13, rel_tol=1e-6)
    assert pred.value_si_max is not None and math.isclose(pred.value_si_max, 1e15, rel_tol=1e-6)


def test_surface_resistivity_recognized_as_unit_and_parses() -> None:
    query = "表面电阻率 >= 1e13 Ohm/sq 的 PEI 牌号"
    decision = route_query(query)
    assert decision.mode == "A"
    assert "value_with_unit_or_enum" in decision.trigger_reasons
    assert "grade_filter_or_lookup" not in decision.trigger_reasons
    assert _find_grades(query, None) == []

    parsed = parse_structured_query(query)
    assert parsed.polymer_family == "PEI"
    assert len(parsed.predicates) == 1
    pred = parsed.predicates[0]
    assert pred.property_name_std == "surface_resistivity"
    assert pred.comparator == "gte"
    assert pred.value_si is not None and math.isclose(pred.value_si, 1e13, rel_tol=1e-6)


def test_unknown_property_still_fails_closed() -> None:
    with pytest.raises(StructuredParseError, match="structured_parse_failed"):
        parse_structured_query("透光率 >= 90% 的 PC 牌号")


def test_bare_scientific_number_fails_closed() -> None:
    with pytest.raises(StructuredParseError, match="structured_parse_failed"):
        parse_structured_query("体积电阻率 >= 1e14 的 PEI 牌号")


def test_unsupported_family_guard_not_bypassed_by_compound_unit() -> None:
    with pytest.raises(StructuredParseError, match="unsupported_polymer_family"):
        parse_structured_query("密度 <= 1.0 g/cm3 的 PVC 牌号")


def test_real_grades_and_blends_preserved() -> None:
    assert _find_grades("Zytel 70G33L", None) == ["Zytel 70G33L"]
    assert _find_grades("Ultem 2300", None) == ["Ultem 2300"]
    assert _find_grades("Moplen HP500N", None) == ["Moplen HP500N"]
    assert _find_grades("PA66/GF30", None) == ["PA66/GF30"]
    assert _find_grades("Ultrason E2010", None) == ["Ultrason E2010"]

    parsed = parse_structured_query("Zytel 70G33L density <= 1.2 g/cm3")
    assert parsed.grade == "Zytel 70G33L"
    assert parsed.predicates[0].property_name_std == "density"
    assert parsed.predicates[0].comparator == "lte"
    assert parsed.predicates[0].value_si == pytest.approx(1.2)

    tokens = extract_exact_tokens("Zytel 70G33L Ultramid B3S PA66/GF30 PC/ABS E2010 SP-1 G170 HP500N")
    for expected in ("70G33L", "B3S", "PA66/GF30", "PA66", "GF30", "ABS", "E2010", "SP-1", "G170", "HP500N"):
        assert expected in tokens


def test_extract_tokens_filters_compound_si_units_without_regressions() -> None:
    sample = "density 0.90 g/cm3, MFR 12 g/10min, impact 10 kJ/m2, dielectric 25 kV/mm"
    for fn in (extract_exact_tokens, extract_search_exact_tokens, extract_grade_model_tokens):
        tokens = set(fn(sample))
        for noise in ("G/CM3", "CM3", "G/10MIN", "10MIN", "KJ/M2", "M2", "KV/MM"):
            assert noise not in tokens, f"{noise} leaked in {fn.__name__}: {tokens}"

    more_units = (
        "kg/m3 J/m2 cm3/10min mL/10min mm/min W/mK W/m-K N/mm N/mm2 "
        "g/m2 mg/m3 m3/h g/cc dg/min Ohm-cm Ohm/sq Pa-s mPa-s kN/m "
        "ppm/K ppm/C 10-6/K e-5/K e-6/K 1e-5 cm2/s mm2/s g/10 min"
    )
    for fn in (extract_exact_tokens, extract_search_exact_tokens, extract_grade_model_tokens):
        tokens = fn(more_units)
        assert tokens == [], f"{fn.__name__} leaked unit tokens: {tokens}"

    # Standards and hyphenated grade/flame identifiers remain intact.
    assert extract_exact_tokens("GB/T 1040") == ["GB/T", "1040"]
    assert extract_exact_tokens("ISO/IEC 60093") == ["ISO", "IEC", "60093"]
    assert extract_exact_tokens("HB-100") == ["HB-100"]
    assert extract_exact_tokens("UL94 V-0 5VA") == ["UL", "94", "V-0", "5VA"]


def test_w17_03_additional_engineering_units_filtered() -> None:
    sample = "stress 500 kgf/cm2, density 60 lb/ft3, MVR 10 m3/10min, WVTR 2 g/24h"
    for fn in (extract_exact_tokens, extract_search_exact_tokens, extract_grade_model_tokens):
        tokens = set(fn(sample))
        for noise in ("KGF/CM2", "LB/FT3", "M3/10MIN", "G/24H", "CM2", "FT3", "10MIN", "24H"):
            assert noise not in tokens, f"{noise} leaked in {fn.__name__}: {tokens}"


@pytest.mark.parametrize(
    "query",
    [
        "体积电阻率 >= 1e1400 Ohm*cm 的 PEI 牌号",
        "体积电阻率 >= 10^400 Ohm*cm 的 PEI 牌号",
        "体积电阻率 >= 1×10^400 Ohm*cm 的 PEI 牌号",
        "体积电阻率 >= 10⁴⁰⁰ Ohm*cm 的 PEI 牌号",
        "体积电阻率 >= 10⁻ Ohm*cm 的 PEI 牌号",
        "体积电阻率 >= 10¹⁻² Ohm*cm 的 PEI 牌号",
        "热变形温度 >= 200 °C，载荷 1e307 GPa",
        "阻燃等级 V-0，厚度 1e400 mm",
        "介电常数 <= 4，在 1e308 Hz",
    ],
)
def test_w17_03_overflow_and_malformed_superscripts_fail_closed(query: str) -> None:
    with pytest.raises(StructuredParseError, match="structured_parse_failed"):
        parse_structured_query(query)


@pytest.mark.parametrize(
    ("query", "expected_val"),
    [
        ("体积电阻率 >= 1⋅10^14 Ohm*cm 的 PEI 牌号", 1e14),
        ("体积电阻率 >= 10^{−14} Ohm*cm 的 PEI 牌号", 1e-14),
    ],
)
def test_w17_03_unicode_dot_and_minus_in_scientific_notation(
    query: str,
    expected_val: float,
) -> None:
    if expected_val < 1e6:
        # Out of physical bounds for volume_resistivity -> still fails closed cleanly.
        with pytest.raises(StructuredParseError, match="structured_parse_failed"):
            parse_structured_query(query)
        return
    parsed = parse_structured_query(query)
    pred = parsed.predicates[0]
    assert pred.property_name_std == "volume_resistivity"
    assert pred.value_si is not None
    assert math.isclose(pred.value_si, expected_val, rel_tol=1e-6)


def test_w17_03_intervals_parses_unicode_dot_and_braced_minus() -> None:
    from polymer_kb.domain.intervals import InvalidIntervalError, parse_value_expression

    dot_expr = parse_value_expression("1⋅10^14")
    assert dot_expr.raw_lower == pytest.approx(1e14)
    minus_expr = parse_value_expression("10^{−14}")
    assert minus_expr.raw_lower == pytest.approx(1e-14)
    for bad in ("10⁻", "10¹⁻²"):
        with pytest.raises(InvalidIntervalError):
            parse_value_expression(bad)


def test_w17_03_scientific_conditions_supported() -> None:
    ul = parse_structured_query("阻燃等级 V-0，厚度 10^0 mm")
    assert ul.predicates[0].condition_thickness_mm == pytest.approx(1.0)

    dk = parse_structured_query("介电常数 <= 4，在 10^3 Hz")
    assert dk.predicates[0].condition_frequency_hz == pytest.approx(1000.0)


@pytest.mark.parametrize(
    ("field", "bad_val"),
    [
        ("value_si", float("inf")),
        ("value_si", float("nan")),
        ("value_si_min", float("-inf")),
        ("value_si_max", float("inf")),
        ("condition_temp_c", float("inf")),
        ("condition_temp_tol_c", float("nan")),
        ("condition_humidity_pct", float("inf")),
        ("condition_humidity_tol_pct", float("inf")),
        ("condition_load_mpa", float("inf")),
        ("condition_load_tol_mpa", float("nan")),
        ("condition_load_kg", float("inf")),
        ("condition_thickness_mm", float("inf")),
        ("condition_thickness_tol_mm", float("nan")),
        ("condition_frequency_hz", float("inf")),
        ("condition_frequency_rel_tol", float("nan")),
    ],
)
def test_w17_03_property_predicate_rejects_inf_and_nan(field: str, bad_val: float) -> None:
    from pydantic import ValidationError

    from polymer_kb.query.models import PropertyPredicate

    kwargs = {"property_name_std": "density", field: bad_val}
    if field == "value_si":
        kwargs["comparator"] = "lte"
    elif field == "value_si_min":
        kwargs["comparator"] = "between"
        kwargs["value_si_max"] = 2.0
    elif field == "value_si_max":
        kwargs["comparator"] = "between"
        kwargs["value_si_min"] = 1.0
    with pytest.raises(ValidationError):
        PropertyPredicate(**kwargs)


@pytest.mark.parametrize(
    ("query", "expected_grade"),
    [
        ("Makrolon 2405E density <= 1.2 g/cm3", "Makrolon 2405E"),
        ("Ultem 1000E 密度", "Ultem 1000E"),
        ("Zytel 101E 拉伸强度", "Zytel 101E"),
        ("Delrin 500E 熔指", "Delrin 500E"),
        ("Lexan 141E 密度", "Lexan 141E"),
    ],
)
def test_w17_03_e_suffix_commercial_grades_preserved(
    query: str,
    expected_grade: str,
) -> None:
    decision = route_query(query)
    assert decision.mode == "A"
    parsed = parse_structured_query(query)
    assert parsed.grade == expected_grade
    assert expected_grade.split()[-1].upper() in extract_exact_tokens(expected_grade)


def test_w17_03_extract_exact_tokens_masks_scientific_expressions() -> None:
    for raw in (
        "1e14",
        "1.5e15",
        "1E+14",
        "1e-5",
        "1x10^14",
        "1×10^14",
        "1*10^14",
        "1⋅10^14",
        "10^14",
        "10^{14}",
        "10^{−14}",
        "10¹⁴",
    ):
        for fn in (extract_exact_tokens, extract_search_exact_tokens, extract_grade_model_tokens):
            assert fn(raw) == [], f"{fn.__name__}({raw!r}) leaked tokens: {fn(raw)}"


def test_w17_03_dimensionless_and_1x10_route_and_pvc_guard() -> None:
    q1 = "体积电阻率 >= 1x10^14 的 PEI 牌号"
    d1 = route_query(q1)
    assert d1.mode == "A"
    assert "grade_filter_or_lookup" not in d1.trigger_reasons
    assert _find_grades(q1, None) == []

    q2 = "介电常数 <= 1x10^0 的 PEI 牌号"
    d2 = route_query(q2)
    assert d2.mode == "A"
    assert "grade_filter_or_lookup" not in d2.trigger_reasons
    assert _find_grades(q2, None) == []

    with pytest.raises(StructuredParseError, match="unsupported_polymer_family"):
        parse_structured_query("密度 <= 1.0 g/cm3 的 PVC 牌号，参考 1x10^14")
    with pytest.raises(StructuredParseError, match="unsupported_polymer_family"):
        parse_structured_query("介电常数 <= 1x10^0 的 PVC 牌号")

