"""W18-03 tests: Mode B unit/sample anti-misrouting regressions."""

from __future__ import annotations

import pytest

from polymer_kb.query.router import StructuredParseError, parse_structured_query, route_query

# ---------------------------------------------------------------------------
# 1. Mode B unit inquiries & academic lab-made sample routing protection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        # v2_b_047
        "SH-BIO2IT-150-white-0# 薄膜的厚度单位是什么（μm），其 MD 与 TD 方向断裂伸长率如何区分？",
        # v2_b_048
        "Report the tensile strength and bending strength units for PI2542-MSCA3-3CF polyimide composites.",
        # v2_b_053
        "芳基酰胺类成核剂改性的 rPET 样品（0-rPET/Am-CBAB）缺口冲击强度是多少 kJ/m2？",
        # Incidental quantity on a pure unit inquiry stays Mode B.
        "SH-BIO2IT-150-white-0# 薄膜厚度 150 μm 的拉伸强度单位是什么？",
        "Report the tensile strength units for PI2542-MSCA3-3CF at 25 °C.",
    ],
)
def test_mode_b_unit_and_academic_sample_stay_mode_b(query: str) -> None:
    decision = route_query(query)
    assert decision.mode == "B", f"expected B for {query!r}, got {decision}"
    assert decision.triggered_mode_a is False
    assert decision.trigger_reasons == ()


@pytest.mark.parametrize(
    "query",
    [
        "Zytel 70G33L 的拉伸强度是多少？",
        "Makrolon 2805 的 UL94 等级和 HDT",
        "Makrolon 2405E 密度",
        "Araldite LY 556 物性参数",
        "ULTEM 2300 的拉伸强度",
        "EXP:pa66_fr_demo:Run-02 拉伸强度",
        "EXP:nist_fmtpe_composite:Run-02 拉伸强度",
        "0-rPET/Am-CBAB 样品拉伸强度 > 60 MPa",
        "SH-BIO2IT-150-white-0# 薄膜的拉伸强度 >= 50 MPa",
        "筛选拉伸强度 >= 120 MPa 且阻燃 V-0 的 PA66 牌号",
    ],
)
def test_commercial_grades_exp_lookups_and_comparators_stay_mode_a(query: str) -> None:
    decision = route_query(query)
    assert decision.mode == "A", f"expected A for {query!r}, got {decision}"
    assert decision.triggered_mode_a is True


@pytest.mark.parametrize(
    "query",
    [
        "筛选拉伸强度 > 100 MPa 的牌号，并说明其单位是什么",
        "Makrolon 2805 阻燃等级 V-0 的测试单位是什么",
        "列出 Makrolon 2805 的密度单位是什么",
        "EXP:pa66_fr_demo:Run-02 拉伸强度单位是什么",
    ],
)
def test_unit_inquiry_with_comparator_rating_or_screen_verb_not_suppressed(
    query: str,
) -> None:
    decision = route_query(query)
    assert decision.triggered_mode_a is True
    assert decision.mode in ("A", "C")


def test_known_alias_slash_grade_with_sample_word_stays_mode_a() -> None:
    query = "PA66/GF30 样品的拉伸强度是多少？"
    decision = route_query(query, alias_registry={"PA66/GF30": ["PA66-GF30"]})
    assert decision.mode == "A"
    assert "grade_filter_or_lookup" in decision.trigger_reasons


# ---------------------------------------------------------------------------
# 1b. W18-03 DEV-FIX regressions ([M4] & [m5])
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "Makrolon 2805 的拉伸强度是多少？单位是什么？",
        "What is the tensile strength and what units are reported for Zytel 70G33L?",
        "Report the tensile strength (MPa) and value of Makrolon 2805 with units.",
        "Makrolon 2805 阻燃等级 UL94 单位是什么",
    ],
)
def test_m4_commercial_grade_lookup_with_unit_wording_never_mode_b(query: str) -> None:
    decision = route_query(query)
    assert decision.mode in ("A", "C"), f"expected A/C for {query!r}, got {decision}"
    assert decision.triggered_mode_a is True


def test_m4_pvc_lookup_with_unit_wording_triggers_unsupported_family_gate() -> None:
    query = "PVC 的拉伸强度是多少？单位是什么？"
    decision = route_query(query)
    assert decision.mode in ("A", "C"), f"expected A/C for {query!r}, got {decision}"
    assert decision.triggered_mode_a is True
    with pytest.raises(StructuredParseError, match="unsupported_polymer_family"):
        parse_structured_query(query)


def test_m5_known_alias_skips_malformed_entry_and_keeps_commercial_blends_mode_a() -> None:
    from polymer_kb.query.router import _is_known_alias_grade

    bad_then_good = {"bad_entry": 12345, "custom/sample": ["CUSTOM-SAMPLE"]}
    assert _is_known_alias_grade("custom/sample", bad_then_good) is True

    # Malformed alias entry before the matching one must not short-circuit to False.
    custom_query = "custom/sample 样品的拉伸强度是多少？"
    decision_alias = route_query(custom_query, alias_registry=bad_then_good)
    assert decision_alias.mode == "A"
    assert "grade_filter_or_lookup" in decision_alias.trigger_reasons

    # Standard commercial blends / GF-reinforced abbreviations stay Mode A even without alias_registry.
    for blend_query in (
        "PA66/GF30 样品的拉伸强度是多少？",
        "PA6/GF30 试样的拉伸强度是多少？",
        "PBT/GF30 样品的弯曲强度是多少？",
    ):
        dec = route_query(blend_query)
        assert dec.mode == "A", f"expected A for {blend_query!r}, got {dec}"
        assert "grade_filter_or_lookup" in dec.trigger_reasons
    # Pure-alpha alloy tokens like PC/ABS route to Mode A when registered in alias_registry.
    dec_pc_abs = route_query(
        "PC/ABS 样品的缺口冲击强度是多少？",
        alias_registry={"PC/ABS": ["PC/ABS"]},
    )
    assert dec_pc_abs.mode == "A"
    assert "grade_filter_or_lookup" in dec_pc_abs.trigger_reasons
