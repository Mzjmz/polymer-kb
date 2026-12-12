"""Interval boundaries, query truth table, and NULL condition equality."""

from __future__ import annotations

import pytest

from polymer_kb.domain import conditions as condition_rules
from polymer_kb.domain.conditions import (
    NULLABLE_CONDITION_FIELDS,
    cond_field_equal,
    conditions_equal,
    value_role_bucket,
)
from polymer_kb.domain.intervals import (
    DEFAULT_REL_EPS,
    InvalidIntervalError,
    NormalizedInterval,
    compute_tol,
    interval_satisfies,
    intervals_intersect,
    parse_value_expression,
    strictly_left,
)

_NUMERIC_FIELDS = (
    "condition_temp_c",
    "condition_humidity_pct",
    "condition_thickness_mm",
    "condition_load_mpa",
    "condition_frequency_hz",
)


def _interval(
    lower: float | None,
    lower_inc: bool,
    upper: float | None,
    upper_inc: bool,
    *,
    relation: str | None = None,
    approximate: bool = False,
) -> NormalizedInterval:
    return NormalizedInterval(
        lower,
        lower_inc,
        upper,
        upper_inc,
        is_approximate=approximate,
        value_relation=relation,
    )


def test_compute_tol_uses_abs_and_rel_eps() -> None:
    assert DEFAULT_REL_EPS == 1e-6
    assert compute_tol(220.0) == pytest.approx(max(1e-4, 1e-6 * 220.0))
    assert compute_tol(0.0) == pytest.approx(1e-4)
    assert compute_tol(10.0, property_name_std="volume_resistivity") == pytest.approx(1e-5)
    assert compute_tol(100.0, property_name_std="tensile_modulus") == pytest.approx(1e-3)


def test_reversed_interval_is_rejected() -> None:
    with pytest.raises(InvalidIntervalError):
        NormalizedInterval(5.0, True, 1.0, True)
    empty = NormalizedInterval(None, False, None, False)
    assert empty.is_empty_bounds is True


def test_intervals_intersect_five_prd_boundaries() -> None:
    tol = 1e-4
    open_above_220 = _interval(220.0, False, None, False, relation="gt")
    closed_through_220 = _interval(200.0, True, 220.0, True, relation="range_closed")
    inner_point = _interval(220.0001, True, 220.0001, True, relation="exact")
    psi_edge = _interval(219.999999, True, 219.999999, True, relation="exact")
    closed_from_220 = _interval(220.0, True, None, False, relation="gte")
    open_below_100 = _interval(None, False, 100.0, False, relation="lt")
    closed_below_100 = _interval(None, False, 100.0, True, relation="lte")
    closed_100_200 = _interval(100.0, True, 200.0, True, relation="range_closed")
    empty = _interval(None, False, None, False)

    assert intervals_intersect(open_above_220, closed_through_220, tol) is False
    assert intervals_intersect(open_above_220, inner_point, tol) is True
    assert intervals_intersect(psi_edge, closed_from_220, tol) is True
    assert intervals_intersect(psi_edge, closed_from_220, compute_tol(220.0)) is True
    assert intervals_intersect(open_below_100, closed_100_200, tol) is False
    assert intervals_intersect(closed_below_100, closed_100_200, tol) is True
    with pytest.raises(InvalidIntervalError):
        intervals_intersect(empty, closed_100_200, tol)
    with pytest.raises(InvalidIntervalError):
        intervals_intersect(closed_100_200, empty, tol)
    with pytest.raises(InvalidIntervalError):
        strictly_left(empty, closed_100_200, tol)


def test_strict_guaranteed_truth_table() -> None:
    exact_high = _interval(220.0001, True, 220.0001, True, relation="exact")
    exact_220 = _interval(220.0, True, 220.0, True, relation="exact")
    gt_220 = _interval(220.0, False, None, False, relation="gt")
    span = _interval(110.0, True, 125.0, True, relation="range_closed")
    open_upper = _interval(None, False, 125.0, False, relation="lt")
    approximate = _interval(185.0, True, 185.0, True, relation="approx", approximate=True)
    empty = _interval(None, False, None, False)

    assert interval_satisfies(exact_high, "gt", value_si=220.0) is True
    assert interval_satisfies(exact_220, "gt", value_si=220.0) is False
    assert interval_satisfies(gt_220, "gt", value_si=220.0) is True
    assert interval_satisfies(span, "gte", value_si=120.0) is False
    assert interval_satisfies(span, "gte", value_si=100.0) is True
    assert interval_satisfies(span, "lte", value_si=130.0) is True
    assert interval_satisfies(span, "lte", value_si=120.0) is False
    assert interval_satisfies(span, "lt", value_si=125.0) is False
    assert interval_satisfies(span, "lt", value_si=126.0) is True
    assert interval_satisfies(open_upper, "lt", value_si=125.0) is True
    assert interval_satisfies(span, "between", value_si_min=100.0, value_si_max=150.0) is True
    assert interval_satisfies(span, "between", value_si_min=115.0, value_si_max=120.0) is False
    assert interval_satisfies(exact_220, "eq", value_si=220.0) is True
    assert interval_satisfies(exact_220, "eq", value_si=221.0) is False
    assert interval_satisfies(span, "eq", value_si=120.0) is False
    assert interval_satisfies(gt_220, "eq", value_si=220.0) is False
    assert interval_satisfies(approximate, "gte", value_si=180.0) is False
    assert interval_satisfies(approximate, "eq", value_si=185.0) is False
    assert interval_satisfies(
        approximate,
        "gte",
        value_si=180.0,
        allow_approximate=True,
    ) is True
    assert interval_satisfies(empty, "gte", value_si=1.0) is False


def test_overlap_candidate_truth_table() -> None:
    span = _interval(110.0, True, 125.0, True, relation="range_closed")
    closed_to_220 = _interval(100.0, True, 220.0, True, relation="range_closed")
    open_to_220 = _interval(100.0, True, 220.0, False, relation="lt")
    inner = _interval(220.0001, True, 220.0001, True, relation="exact")
    exact_220 = _interval(220.0, True, 220.0, True, relation="exact")
    policy = "overlap_candidate"

    assert interval_satisfies(span, "gte", value_si=120.0, policy=policy) is True
    assert interval_satisfies(span, "gte", value_si=130.0, policy=policy) is False
    assert interval_satisfies(closed_to_220, "gt", value_si=220.0, policy=policy) is False
    assert interval_satisfies(open_to_220, "gt", value_si=220.0, policy=policy) is False
    assert interval_satisfies(inner, "gt", value_si=220.0, policy=policy) is True
    assert interval_satisfies(span, "lte", value_si=120.0, policy=policy) is True
    assert interval_satisfies(span, "lt", value_si=110.0, policy=policy) is False
    assert interval_satisfies(span, "lt", value_si=111.0, policy=policy) is True
    assert interval_satisfies(
        span,
        "between",
        value_si_min=120.0,
        value_si_max=180.0,
        policy=policy,
    ) is True
    assert interval_satisfies(
        span,
        "between",
        value_si_min=130.0,
        value_si_max=180.0,
        policy=policy,
    ) is False
    assert interval_satisfies(exact_220, "eq", value_si=220.0, policy=policy) is True
    assert interval_satisfies(span, "eq", value_si=120.0, policy=policy) is True
    assert interval_satisfies(span, "eq", value_si=90.0, policy=policy) is False


@pytest.mark.parametrize(
    ("raw", "relation", "lower", "upper"),
    [
        ("110-125", "range_closed", 110.0, 125.0),
        ("110–125", "range_closed", 110.0, 125.0),
        ("110 to 125", "range_closed", 110.0, 125.0),
        ("[110, 125]", "range_closed", 110.0, 125.0),
        ("> 220", "gt", 220.0, None),
        (">= 220", "gte", 220.0, None),
        ("≥ 220", "gte", 220.0, None),
        ("< 100", "lt", None, 100.0),
        ("<= 100", "lte", None, 100.0),
        ("≤ 100", "lte", None, 100.0),
        ("185", "exact", 185.0, 185.0),
        ("1e15", "exact", 1e15, 1e15),
    ],
)
def test_parse_supported_expressions(
    raw: str,
    relation: str,
    lower: float | None,
    upper: float | None,
) -> None:
    parsed = parse_value_expression(raw)
    assert parsed.value_relation == relation
    if lower is None:
        assert parsed.raw_lower is None
    else:
        assert parsed.raw_lower == pytest.approx(lower)
    if upper is None:
        assert parsed.raw_upper is None
    else:
        assert parsed.raw_upper == pytest.approx(upper)


def test_parse_approximate_and_scientific_notation() -> None:
    for raw in ("~185", "≈185", "approx. 185", "ca. 185", "approx 185"):
        parsed = parse_value_expression(raw)
        assert parsed.value_relation == "approx"
        assert parsed.is_approximate is True
        assert parsed.raw_lower == pytest.approx(185.0)
        assert parsed.raw_upper == pytest.approx(185.0)
        assert parsed.lower_inc is True
        assert parsed.upper_inc is True

    caret = parse_value_expression("1.2×10^15")
    spaced = parse_value_expression("1.2 x 10¹⁵")
    assert caret.raw_lower == pytest.approx(1.2e15)
    assert spaced.raw_lower == pytest.approx(1.2e15)
    assert caret.value_relation == "exact"


@pytest.mark.parametrize("raw", ["185 ± 5", "185 +/- 5", "185+/-5"])
def test_plus_minus_is_rejected_without_rewriting(raw: str) -> None:
    parsed = parse_value_expression(raw)
    assert parsed.value_relation == "plus_minus_unsupported"
    assert parsed.raw_lower is None
    assert parsed.raw_upper is None


@pytest.mark.parametrize("raw", ["(100, 200]", "[100, 200)", "(100, 200)", "(100,200]"])
def test_bounded_open_intervals_are_rejected(raw: str) -> None:
    parsed = parse_value_expression(raw)
    assert parsed.value_relation == "bounded_open_unsupported"
    assert parsed.raw_lower is None
    assert parsed.raw_upper is None


@pytest.mark.parametrize("raw", ["200-100", "200 to 100", "[200, 100]"])
def test_reversed_ranges_are_not_swapped(raw: str) -> None:
    with pytest.raises(InvalidIntervalError, match="reversed"):
        parse_value_expression(raw)


@pytest.mark.parametrize("field_name", NULLABLE_CONDITION_FIELDS)
def test_null_three_way_equality_for_every_nullable_field(field_name: str) -> None:
    assert cond_field_equal(field_name, None, None) is True
    present: object
    if field_name in _NUMERIC_FIELDS:
        present = 0.0
    elif field_name == "specimen_code":
        present = "1A"
    else:
        present = "ISO 527"
    assert cond_field_equal(field_name, None, present) is False
    assert cond_field_equal(field_name, present, None) is False
    assert cond_field_equal(field_name, present, present) is True


def test_zero_is_not_null_and_tolerances_match_prd() -> None:
    assert cond_field_equal("condition_temp_c", 0.0, None) is False
    assert cond_field_equal("condition_temp_c", 0.0, 0.0) is True
    assert cond_field_equal("condition_temp_c", 20.0, 22.0) is True
    assert cond_field_equal("condition_temp_c", 20.0, 22.1) is False
    assert cond_field_equal("condition_humidity_pct", 50.0, 55.0) is True
    assert cond_field_equal("condition_humidity_pct", 50.0, 56.0) is False
    assert cond_field_equal("condition_thickness_mm", 1.0, 1.05) is True
    assert cond_field_equal("condition_thickness_mm", 1.0, 1.06) is False
    assert cond_field_equal("condition_load_mpa", 1.0, 1.05) is True
    assert cond_field_equal("condition_load_mpa", 1.0, 1.06) is False
    assert cond_field_equal("condition_frequency_hz", 100.0, 105.0) is True
    assert cond_field_equal("condition_frequency_hz", 100.0, 110.0) is False
    assert cond_field_equal("specimen_code", "1A", "1B") is False
    assert cond_field_equal("test_standard_family", "ISO 527", "ISO 179") is False
    with pytest.raises(ValueError):
        cond_field_equal("condition_state", "dry", "dry")


def test_conditions_equal_requires_state_and_every_field() -> None:
    left = condition_rules.TestCondition(
        condition_state="dry",
        condition_temp_c=23.0,
        specimen_code="1A",
        test_standard_family="ISO 527",
    )
    same = condition_rules.TestCondition(
        condition_state="dry",
        condition_temp_c=24.5,
        specimen_code="1A",
        test_standard_family="ISO 527",
    )
    other_state = condition_rules.TestCondition(
        condition_state="conditioned",
        condition_temp_c=23.0,
        specimen_code="1A",
        test_standard_family="ISO 527",
    )
    other_specimen = condition_rules.TestCondition(
        condition_state="dry",
        condition_temp_c=23.0,
        specimen_code="1B",
        test_standard_family="ISO 527",
    )
    assert conditions_equal(left, same) is True
    assert conditions_equal(left, other_state) is False
    assert conditions_equal(left, other_specimen) is False
    assert conditions_equal(condition_rules.TestCondition(), condition_rules.TestCondition()) is True


@pytest.mark.parametrize(
    ("role", "bucket"),
    [
        ("typical", "typical_or_nominal"),
        ("Nominal", "typical_or_nominal"),
        ("min", "min"),
        ("max", "max"),
        ("unspecified", "unspecified"),
    ],
)
def test_value_role_bucket(role: str, bucket: str) -> None:
    assert value_role_bucket(role) == bucket


def test_unknown_value_role_is_rejected() -> None:
    with pytest.raises(ValueError):
        value_role_bucket("average")
