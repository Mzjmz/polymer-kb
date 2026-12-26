"""W18-03 tests: Mode B unit/sample anti-misrouting & Mode D bilingual lit queries."""

from __future__ import annotations

import re

import pytest

from polymer_kb.experiments.advisor import (
    build_external_literature_queries,
    build_external_literature_query,
)
from polymer_kb.experiments.models import (
    FormulationComponentInput,
    ProjectAnalysisSnapshot,
    RedlineItem,
    RunSummary,
    TargetGapItem,
    TargetSpecItem,
)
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


# ---------------------------------------------------------------------------
# 2. Mode D bilingual external literature query enhancement
# ---------------------------------------------------------------------------


def _nist_fmtpe_snapshot() -> ProjectAnalysisSnapshot:
    return ProjectAnalysisSnapshot(
        project_id="prj_fmtpe",
        project_code="nist_fmtpe_composite",
        scope_tag="project:nist_fmtpe_composite",
        title="NIST FM-TPE Thermal Conductive Composite",
        polymer_family="MULTI",
        status="active",
        target_spec=[
            TargetSpecItem(
                property_name_std="tensile_strength",
                op=">=",
                target_value=8.0,
                unit="MPa",
                priority="must",
            ),
            TargetSpecItem(
                property_name_std="elongation_at_break",
                op=">=",
                target_value=150.0,
                unit="%",
                priority="must",
            ),
            TargetSpecItem(
                property_name_std="thermal_conductivity",
                op=">=",
                target_value=1.5,
                unit="W/(m·K)",
                priority="must",
            ),
        ],
        run_count=2,
        runs=[
            RunSummary(
                run_id="r1",
                run_code="Run-01",
                overall_status="completed",
                formulation=[
                    FormulationComponentInput(
                        component_role="matrix",
                        material_name="FM-TPE",
                        amount_value=70.0,
                        amount_unit="wt%",
                    ),
                    FormulationComponentInput(
                        component_role="filler",
                        material_name="BN",
                        amount_value=30.0,
                        amount_unit="wt%",
                    ),
                ],
            )
        ],
        target_gaps=[
            TargetGapItem(
                property_name_std="tensile_strength",
                op=">=",
                target_display=">= 8 MPa",
                priority="must",
                met=False,
            ),
            TargetGapItem(
                property_name_std="elongation_at_break",
                op=">=",
                target_display=">= 150 %",
                priority="must",
                met=False,
            ),
            TargetGapItem(
                property_name_std="thermal_conductivity",
                op=">=",
                target_display=">= 1.5 W/(m·K)",
                priority="must",
                met=False,
            ),
        ],
    )


def _nist_epoxy_aging_snapshot() -> ProjectAnalysisSnapshot:
    return ProjectAnalysisSnapshot(
        project_id="prj_epoxy",
        project_code="nist_epoxy_aging",
        scope_tag="project:nist_epoxy_aging",
        title="NIST Epoxy Al2O3 Hygrothermal Aging",
        polymer_family="EPOXY",
        status="active",
        target_spec=[
            TargetSpecItem(
                property_name_std="glass_transition_temp",
                op=">=",
                target_value=165.0,
                unit="°C",
                priority="must",
            )
        ],
        run_count=2,
        runs=[
            RunSummary(
                run_id="r1",
                run_code="Run-01",
                overall_status="completed",
                formulation=[
                    FormulationComponentInput(
                        component_role="matrix",
                        material_name="epoxy resin",
                        amount_value=80.0,
                        amount_unit="wt%",
                    ),
                    FormulationComponentInput(
                        component_role="filler",
                        material_name="Al2O3",
                        amount_value=20.0,
                        amount_unit="wt%",
                    ),
                ],
            )
        ],
        target_gaps=[
            TargetGapItem(
                property_name_std="glass_transition_temp",
                op=">=",
                target_display=">= 165 °C",
                priority="must",
                met=False,
            )
        ],
    )


def _pa66_fr_demo_snapshot() -> ProjectAnalysisSnapshot:
    return ProjectAnalysisSnapshot(
        project_id="prj_pa66",
        project_code="pa66_fr_demo",
        scope_tag="project:pa66_fr_demo",
        title="PA66 Flame Retardant Demo",
        polymer_family="PA66",
        status="active",
        target_spec=[
            TargetSpecItem(
                property_name_std="notched_impact_kj_m2",
                op=">=",
                target_value=14.0,
                unit="kJ/m2",
                priority="must",
            ),
            TargetSpecItem(
                property_name_std="ul94_rating",
                op="==",
                enum_value="V-0",
                priority="must",
            ),
        ],
        run_count=2,
        runs=[
            RunSummary(
                run_id="r1",
                run_code="Run-01",
                overall_status="completed",
                formulation=[
                    FormulationComponentInput(
                        component_role="matrix",
                        material_name="PA66",
                        amount_value=60.0,
                        amount_unit="wt%",
                    ),
                    FormulationComponentInput(
                        component_role="flame_retardant",
                        material_name="ADP",
                        amount_value=14.0,
                        amount_unit="wt%",
                    ),
                ],
            )
        ],
        target_gaps=[
            TargetGapItem(
                property_name_std="notched_impact_kj_m2",
                op=">=",
                target_display=">= 14 kJ/m2",
                priority="must",
                met=False,
            ),
            TargetGapItem(
                property_name_std="ul94_rating",
                op="==",
                target_display="V-0",
                priority="must",
                met=False,
            ),
        ],
        redlines=[
            RedlineItem(
                run_code="Run-02",
                severity="blocker",
                failure_category="surface_blooming",
                summary_text="添加过量阻燃剂导致表面起霜和迁移析出",
            )
        ],
    )


def test_nist_fmtpe_composite_queries_strip_multi_and_ratio_noise() -> None:
    snap = _nist_fmtpe_snapshot()
    user_query = (
        "针对 FM-TPE 30:70/50:50/70:30 导热弹性体复合材料，如何在 >= 8 MPa、"
        "加工温度 212 °C 与 215 °C、老化 90天 条件下兼顾拉伸强度与断裂伸长率？"
    )
    queries = build_external_literature_queries(snap, user_query)
    assert len(queries) == 2

    for q in queries:
        assert re.search(r"\bMULTI\b", q, re.IGNORECASE) is None
        assert "30:70" not in q
        assert "50:50" not in q
        assert "70:30" not in q
        assert "212" not in q
        assert "215" not in q
        assert "90天" not in q
        assert ">= 8 MPa" not in q
        assert "FM-TPE" not in q

    joined_lower = " ".join(queries).lower()
    assert "tpe" in joined_lower
    assert "elastomer" in joined_lower
    assert "thermal conductivity" in joined_lower
    assert "tensile strength" in joined_lower
    assert "elongation" in joined_lower
    assert "弹性体" in queries[1]
    assert "导热" in queries[1]


def test_nist_epoxy_aging_queries_strip_temp_days_and_add_bilingual_mechanism() -> None:
    snap = _nist_epoxy_aging_snapshot()
    user_query = (
        "Al2O3/环氧树脂在 212 °C、215 °C 高温老化与 85 °C/85% RH 湿热老化 90天 后，"
        "如何提升玻璃化转变温度 Tg 的稳定性？"
    )
    queries = build_external_literature_queries(snap, user_query)
    assert len(queries) == 2

    for q in queries:
        assert "212" not in q
        assert "215" not in q
        assert "85 °C" not in q
        assert "85% RH" not in q
        assert "90天" not in q

    q2_lower = queries[1].lower()
    assert "epoxy" in q2_lower
    assert "al2o3" in q2_lower
    assert "aging" in q2_lower
    assert "glass transition temperature" in q2_lower
    assert "tg" in q2_lower
    assert "环氧树脂" in queries[1]
    assert "老化" in queries[1]
    assert "玻璃化转变温度" in queries[1]


def test_pa66_fr_demo_redline_query_no_regression() -> None:
    snap = _pa66_fr_demo_snapshot()
    q1 = build_external_literature_query(snap, "如何抑制起霜并提高缺口冲击？")
    assert "PA66" in q1
    assert "notched impact" in q1.lower()
    assert "缺口冲击" in q1
    assert "ul94" in q1.lower()
    assert "blooming" in q1.lower()

    queries = build_external_literature_queries(snap, "如何抑制起霜并提高缺口冲击？")
    assert 1 <= len(queries) <= 2
    assert queries[0] == q1


def test_m6_preserves_3d_printing_avoids_generic_polyester_pet_and_word_boundary_truncation() -> None:
    # 1) "3D打印" / "2D" / "4D" must not be stripped as duration units.
    snap_multi = _nist_fmtpe_snapshot()
    q_3d = build_external_literature_query(snap_multi, "3D打印导热复合材料与2D填料分散性如何？")
    assert "3D打印" in q_3d
    assert "2D" in q_3d

    # 2) Generic "聚酯" / "不饱和聚酯" must not be mis-mapped to PET.
    snap_polyester = ProjectAnalysisSnapshot(
        project_id="prj_up",
        project_code="up_demo",
        scope_tag="project:up_demo",
        title="不饱和聚酯树脂固化研究",
        polymer_family="MULTI",
        status="active",
        run_count=1,
        runs=[
            RunSummary(
                run_id="r1",
                run_code="Run-01",
                overall_status="completed",
                formulation=[
                    FormulationComponentInput(
                        component_role="matrix",
                        material_name="不饱和聚酯",
                        amount_value=100.0,
                        amount_unit="wt%",
                    )
                ],
            )
        ],
    )
    q_up = build_external_literature_queries(snap_polyester, "不饱和聚酯在湿热老化后的稳定性如何？")
    for q in q_up:
        assert re.search(r"\bPET\b", q) is None

    # 3) Word-boundary truncation must not chop chemical tokens like Al2O3 into "Al".
    from polymer_kb.experiments.advisor import _truncate_word_boundary

    prefix = ("热稳定性与界面相容性优化分析研究评估指标汇总数据对比分析说明 " * 4)[:76]
    padded = f"{prefix} Al2O3 filler dispersion study"
    assert len(prefix) == 76
    truncated = _truncate_word_boundary(padded, 80)
    assert "Al2O3" not in truncated and not truncated.endswith("Al")
    q_trunc = build_external_literature_query(_nist_epoxy_aging_snapshot(), padded)
    assert re.search(r"\bAl2?(?!O3)\b", q_trunc) is None
    assert "Al2O3" in q_trunc
