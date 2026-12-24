"""Comprehensive offline tests for Stage 10.5-A Worker 3 (`W105-03`):
- Router/PG-Gate scientific fixes (B5/B6, Top-N/Pareto routing, thickness_envelope_max)
- Answerer Mode C empty-gate Near-Miss preservation
- Mode D advisor guardrail anti-FP & bypass hardening (B7)
- DoE pure-NumPy statistical calibration (B10)
"""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any, Self

import numpy as np
import pytest

from polymer_kb.experiments import doe as doe_mod
from polymer_kb.experiments.advisor import audit_proposal_guardrails
from polymer_kb.experiments.analytics import compute_project_analysis
from polymer_kb.experiments.doe import generate_doe_recommendation
from polymer_kb.experiments.models import (
    FormulationComponentInput,
    OutcomeNoteInput,
    ProcessParamInput,
    ProjectSpecInput,
    RunPropertySummary,
    RunSummary,
    TargetSpecItem,
)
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

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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


def _pa66_project() -> ProjectSpecInput:
    return ProjectSpecInput(
        project_code="w105_pa66_fr",
        title="PA66-GF30 FR Test",
        polymer_family="PA66",
        status="active",
        target_spec=[
            TargetSpecItem(
                property_name_std="tensile_strength",
                op=">=",
                target_value=135.0,
                unit="MPa",
                condition_state="dry",
                priority="must",
            ),
            TargetSpecItem(
                property_name_std="notched_impact_kj_m2",
                op=">=",
                target_value=10.0,
                unit="kJ/m2",
                condition_state="dry",
                priority="must",
            ),
            TargetSpecItem(
                property_name_std="ul94_rating",
                op="==",
                enum_value="V-0",
                condition_state="unspecified",
                priority="must",
            ),
        ],
        constraints={"max_melt_temp_c": 300.0, "halogen_free": True},
    )


def _pa66_runs_3() -> list[RunSummary]:
    return [
        RunSummary(
            run_id="r1",
            run_code="Run-01",
            run_date="2026-03-01",
            overall_status="partial",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66 Neat Resin", amount_value=57.5, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="flame_retardant", material_name="Aluminum Diethylphosphinate (ADP)", amount_value=12.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="antioxidant", material_name="Irganox 1098", amount_value=0.5, amount_unit="wt%"),
            ],
            process_params=[
                ProcessParamInput(stage="compounding", param_name_std="melt_temp", raw_value_str="285 C", si_value=285.0, si_unit="°C"),
            ],
            properties=[
                RunPropertySummary(prop_id="p1", property_name_std="tensile_strength", si_lower=152.0, si_upper=152.0, si_unit="MPa", condition_state="dry"),
                RunPropertySummary(prop_id="p2", property_name_std="notched_impact_kj_m2", si_lower=11.2, si_upper=11.2, si_unit="kJ/m2", condition_state="dry"),
                RunPropertySummary(prop_id="p3", property_name_std="ul94_rating", enum_value_std="V-1"),
            ],
        ),
        RunSummary(
            run_id="r2",
            run_code="Run-02",
            parent_run_code="Run-01",
            run_date="2026-03-04",
            overall_status="failed",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66 Neat Resin", amount_value=53.5, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="flame_retardant", material_name="Aluminum Diethylphosphinate (ADP)", amount_value=16.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="antioxidant", material_name="Irganox 1098", amount_value=0.5, amount_unit="wt%"),
            ],
            process_params=[
                ProcessParamInput(stage="compounding", param_name_std="melt_temp", raw_value_str="282 C", si_value=282.0, si_unit="°C"),
            ],
            properties=[
                RunPropertySummary(prop_id="p4", property_name_std="tensile_strength", si_lower=121.0, si_upper=121.0, si_unit="MPa", condition_state="dry"),
                RunPropertySummary(prop_id="p5", property_name_std="notched_impact_kj_m2", si_lower=6.4, si_upper=6.4, si_unit="kJ/m2", condition_state="dry"),
                RunPropertySummary(prop_id="p6", property_name_std="ul94_rating", enum_value_std="V-0"),
            ],
            outcomes=[
                OutcomeNoteInput(
                    outcome_type="failure_mode",
                    severity="blocker",
                    failure_category="brittle_fracture",
                    summary_text="16 wt% ADP caused brittle fracture.",
                )
            ],
        ),
        RunSummary(
            run_id="r3",
            run_code="Run-03",
            parent_run_code="Run-01",
            run_date="2026-03-08",
            overall_status="partial",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66 Neat Resin", amount_value=48.5, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="flame_retardant", material_name="Aluminum Diethylphosphinate (ADP)", amount_value=15.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="toughener", material_name="POE-g-MAH", amount_value=5.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="compatibilizer", material_name="SMA", amount_value=1.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="antioxidant", material_name="Irganox 1098", amount_value=0.5, amount_unit="wt%"),
            ],
            process_params=[
                ProcessParamInput(stage="compounding", param_name_std="melt_temp", raw_value_str="285 C", si_value=285.0, si_unit="°C"),
            ],
            properties=[
                RunPropertySummary(prop_id="p7", property_name_std="tensile_strength", si_lower=133.0, si_upper=133.0, si_unit="MPa", condition_state="dry"),
                RunPropertySummary(prop_id="p8", property_name_std="notched_impact_kj_m2", si_lower=11.8, si_upper=11.8, si_unit="kJ/m2", condition_state="dry"),
                RunPropertySummary(prop_id="p9", property_name_std="ul94_rating", enum_value_std="V-0"),
            ],
        ),
    ]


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
        "PPA 拉伸强度 >= 200 MPa 牌号",
        "PPSU 耐高温牌号",
        "PES 拉伸强度 >= 70 MPa 牌号",
        "PA9T 拉伸强度 >= 150 MPa 牌号",
        "PA612 拉伸强度 >= 60 MPa 牌号",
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
    # Half-bounded "< 80" must NOT satisfy ">= 70"
    pred_gte = PropertyPredicate(property_name_std="tensile_strength", comparator="gte", value_si=70.0)
    out_gte = _eval_predicate_near_miss(
        pred_gte,
        [{"property_name_std": "tensile_strength", "value_role": "typical", "si_lower": None, "si_upper": 80.0, "si_unit": "MPa"}],
    )
    assert out_gte["status"] != "satisfied"

    # Half-bounded "> 100" must NOT satisfy "<= 120"
    pred_lte = PropertyPredicate(property_name_std="tensile_strength", comparator="lte", value_si=120.0)
    out_lte = _eval_predicate_near_miss(
        pred_lte,
        [{"property_name_std": "tensile_strength", "value_role": "typical", "si_lower": 100.0, "si_upper": None, "si_unit": "MPa"}],
    )
    assert out_lte["status"] != "satisfied"

    # Half-bounded "> 100" must NOT satisfy "between 90 and 110"
    pred_btw = PropertyPredicate(property_name_std="tensile_strength", comparator="between", value_si_min=90.0, value_si_max=110.0)
    out_btw = _eval_predicate_near_miss(
        pred_btw,
        [{"property_name_std": "tensile_strength", "value_role": "typical", "si_lower": 100.0, "si_upper": None, "si_unit": "MPa"}],
    )
    assert out_btw["status"] != "satisfied"

    # Range "[100, 120]" must NOT satisfy "= 100"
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


# ---------------------------------------------------------------------------
# 3. Advisor Mode D guardrail anti-FP & bypass hardening (B7)
# ---------------------------------------------------------------------------


def test_advisor_valid_recipe_with_total_and_history_deltas_passes() -> None:
    snap = compute_project_analysis(_pa66_project(), _pa66_runs_3(), project_id="p1", scope_tag="project:w105_pa66_fr")
    proposal = """## 2. 课题历史变量规律与避坑红线
### 关键历史规律（基于 `[Run-01 → Run-02]` 与 `[Run-01 → Run-03]`）
- `+3 wt% ADP`（12→15） + `+5 wt% POE-g-MAH` + `+1 wt% SMA` → tensile ↓19 MPa
- ADP 用量提升 +4 wt%、POE 调整至 5 wt%
- 对比 Run-01 (12 wt%) 与 Run-03 (14 wt%)

## 3. 下一轮对照实验建议方案（2~4 组）
### Exp-A：平衡优化方案
- 配方：PA66 53.5 wt% + GF30 30 wt% + ADP 11.5 wt% + POE-g-MAH 4.5 wt% + Irganox 1098 0.5 wt%（合计 100.0 wt%）
- 避免 Run-02 脆性断裂红线。

| 组分 | 用量 |
| --- | --- |
| PA66 Neat Resin | 49.5 wt% |
| GF30 | 30.0 wt% |
| ADP | 15.0 wt% |
| POE-g-MAH | 5.0 wt% |
| Irganox 1098 | 0.5 wt% |
| **合计** | **100.0 wt%** |

## 4. 优先验证测试项与风险提示
- 复测 ADP 11.5 wt% 与 POE-g-MAH 4.5 wt% 体系的缺口冲击强度。
"""
    warnings = audit_proposal_guardrails(proposal, snap)
    assert not any(w.code == "formulation_wt_sum_violation" for w in warnings)


def test_advisor_catches_zone_temp_fahrenheit_adjust_bypass_and_pred_synonyms() -> None:
    snap = compute_project_analysis(_pa66_project(), _pa66_runs_3(), project_id="p1", scope_tag="project:w105_pa66_fr")

    zone_w = audit_proposal_guardrails(
        "## 3. 下一轮对照实验建议方案\n- 双螺杆各温区：260/280/320/290/285 °C\n- 避免 Run-02。\n",
        snap,
    )
    assert any(w.code == "constraint_temp_exceeded" and "320" in w.message for w in zone_w)

    fahr_w = audit_proposal_guardrails(
        "## 3. 下一轮对照实验建议方案\n- 挤出温度设定为 600 °F\n- 避免 Run-02。\n",
        snap,
    )
    assert any(w.code == "constraint_temp_exceeded" and "600 °F" in w.message for w in fahr_w)

    bypass_w = audit_proposal_guardrails(
        "## 3. 下一轮对照实验建议方案\n- 基于 Run-01 配方调整为 PA66 55 wt% + GF30 30 wt% + ADP 20 wt%\n- 避免 Run-02。\n",
        snap,
    )
    assert any(w.code == "formulation_wt_sum_violation" and "105" in w.message for w in bypass_w)

    for pred_line in (
        "该方案有望在 145 MPa 左右。",
        "拉伸强度稳定在 148 MPa。",
        "估计可达 145.2 兆帕。",
        "Projected TS: 142.5 MPa",
        "TS ≈ 142.5 MPa",
        "预计下一轮拉伸强度为 142.5-142.8 MPa。",
    ):
        ws = audit_proposal_guardrails(
            f"## 3. 下一轮对照实验建议方案\n- {pred_line}\n- 避免 Run-02。\n",
            snap,
        )
        assert any(w.code == "fabricated_exact_prediction_warning" for w in ws), pred_line


# ---------------------------------------------------------------------------
# 4. DoE statistical calibration (B10)
# ---------------------------------------------------------------------------


def test_doe_noise_levels_per_target_gate_min_r2_and_condition_aware_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert 0.15 in doe_mod._GP_NOISE_LEVELS
    assert 0.30 in doe_mod._GP_NOISE_LEVELS

    # 6 total non-aborted runs, but tensile has only 3 measured (3 pending_test):
    # per-target gate MUST skip GP fitting for tensile!
    runs_partial: list[RunSummary] = []
    for i in range(6):
        adp = 10.0 + i
        props = [
            RunPropertySummary(
                prop_id=f"imp_{i}",
                property_name_std="notched_impact_kj_m2",
                si_lower=10.0 + 0.5 * i,
                si_upper=10.0 + 0.5 * i,
                si_unit="kJ/m2",
                condition_state="dry",
            )
        ]
        if i < 3:
            props.append(
                RunPropertySummary(
                    prop_id=f"ts_{i}",
                    property_name_std="tensile_strength",
                    si_lower=150.0 - 2.0 * i,
                    si_upper=150.0 - 2.0 * i,
                    si_unit="MPa",
                    condition_state="dry",
                )
            )
        runs_partial.append(
            RunSummary(
                run_id=f"rp_{i}",
                run_code=f"Run-{i + 1:02d}",
                run_date=f"2026-03-{i + 1:02d}",
                overall_status="partial" if i < 3 else "pending_test",
                formulation=[
                    FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=60.0 - adp, amount_unit="wt%"),
                    FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30.0, amount_unit="wt%"),
                    FormulationComponentInput(component_role="flame_retardant", material_name="ADP", amount_value=adp, amount_unit="wt%"),
                ],
                process_params=[
                    ProcessParamInput(stage="compounding", param_name_std="melt_temp", raw_value_str="285 C", si_value=285.0, si_unit="°C"),
                ],
                properties=props,
            )
        )
    proj = ProjectSpecInput(
        project_code="w105_doe_gate",
        title="DoE Gate",
        polymer_family="PA66",
        target_spec=[
            TargetSpecItem(property_name_std="tensile_strength", op=">=", target_value=140.0, unit="MPa", condition_state="dry", priority="must"),
            TargetSpecItem(property_name_std="notched_impact_kj_m2", op=">=", target_value=11.0, unit="kJ/m2", condition_state="dry", priority="must"),
        ],
    )
    snap_partial = compute_project_analysis(proj, runs_partial, project_id="pd1", scope_tag="project:w105_doe_gate")
    rec_partial = generate_doe_recommendation(snap_partial)
    assert any("tensile_strength" in n and "跳过 GP" in n for n in rec_partial.notes)

    # min(loocv_r2): even if one target has R^2=0.95 and the other has R^2=0.10,
    # confidence/uncertainty_tier MUST be "low"!
    class _FakeGP:
        _calls = 0

        def __init__(self) -> None:
            self.loocv_r2_: float | None = None
            self.loocv_rmse_: float | None = 1.0

        def fit(self, _x: np.ndarray, _y: np.ndarray) -> Self:
            _FakeGP._calls += 1
            self.loocv_r2_ = 0.95 if _FakeGP._calls == 1 else 0.10
            return self

        def predict(self, x_cand: np.ndarray, *, return_std: bool = True) -> Any:
            m = np.asarray(x_cand).shape[0]
            mu = np.full(m, 120.0)
            std = np.full(m, 5.0)
            return (mu, std) if return_std else mu

    monkeypatch.setattr(doe_mod, "Matern52GaussianProcess", _FakeGP)
    runs_full = []
    for i in range(8):
        adp = 10.0 + i * 0.5
        runs_full.append(
            RunSummary(
                run_id=f"rf_{i}",
                run_code=f"Run-{i + 1:02d}",
                run_date=f"2026-04-{i + 1:02d}",
                overall_status="partial",
                formulation=[
                    FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=60.0 - adp, amount_unit="wt%"),
                    FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30.0, amount_unit="wt%"),
                    FormulationComponentInput(component_role="flame_retardant", material_name="ADP", amount_value=adp, amount_unit="wt%"),
                ],
                properties=[
                    RunPropertySummary(prop_id=f"fts_{i}", property_name_std="tensile_strength", si_lower=140.0 + i, si_upper=140.0 + i, si_unit="MPa", condition_state="dry"),
                    RunPropertySummary(prop_id=f"fimp_{i}", property_name_std="notched_impact_kj_m2", si_lower=10.0 + 0.2 * i, si_upper=10.0 + 0.2 * i, si_unit="kJ/m2", condition_state="dry"),
                ],
            )
        )
    snap_full = compute_project_analysis(proj, runs_full, project_id="pd2", scope_tag="project:w105_doe_gate")
    rec_full = generate_doe_recommendation(snap_full)
    assert rec_full.confidence == "low"
    assert rec_full.uncertainty_tier == "low"

    # Condition-aware _extract_targets: separate 0.45 MPa vs 1.8 MPa HDT cleanly.
    spec_hdt_18: Any = SimpleNamespace(
        property_name_std="hdt",
        op=">=",
        target_value=200.0,
        target_upper=None,
        unit="°C",
        enum_value=None,
        condition_state="dry",
        priority="must",
        condition_load_mpa=1.8,
        condition_thickness_mm=None,
        test_standard_family=None,
    )
    hdt_runs: Sequence[Any] = [
        SimpleNamespace(
            properties=[
                SimpleNamespace(property_name_std="hdt", condition_state="dry", condition_load_mpa=0.45, si_lower=260.0, si_upper=260.0, si_unit="°C", raw_value_str="260", test_standard_raw="ISO 75"),
                SimpleNamespace(property_name_std="hdt", condition_state="dry", condition_load_mpa=1.8, si_lower=210.0, si_upper=210.0, si_unit="°C", raw_value_str="210", test_standard_raw="ISO 75"),
            ]
        ),
        SimpleNamespace(
            properties=[
                SimpleNamespace(property_name_std="hdt", condition_state="dry", condition_load_mpa=0.45, si_lower=255.0, si_upper=255.0, si_unit="°C", raw_value_str="255", test_standard_raw="ISO 75"),
                SimpleNamespace(property_name_std="hdt", condition_state="dry", condition_load_mpa=1.8, si_lower=205.0, si_upper=205.0, si_unit="°C", raw_value_str="205", test_standard_raw="ISO 75"),
            ]
        ),
    ]
    fake_snap: Any = SimpleNamespace(target_spec=[spec_hdt_18])
    extracted = doe_mod._extract_targets(fake_snap, hdt_runs)
    assert len(extracted) == 1
    assert extracted[0].obs_values == (210.0, 205.0)


# ---------------------------------------------------------------------------
# 5. Adversarial review regression tests (P1-3, P1-6, P1-7, P2-10, P2-11, P2-12)
# ---------------------------------------------------------------------------


def test_p1_3_inline_setpoint_bypass_blocked_in_advisor() -> None:
    snap = compute_project_analysis(_pa66_project(), _pa66_runs_3(), project_id="p1", scope_tag="project:w105_pa66_fr")

    w1 = audit_proposal_guardrails(
        "## 3. 下一轮对照实验建议方案\n- 配方：PA66 60 wt% + GF30 30 wt% + ADP 10 wt% + POE-g-MAH 提升至 12 wt%\n- 避免 Run-02。\n",
        snap,
    )
    assert any(w.code == "formulation_wt_sum_violation" and w.severity == "blocker" and "112" in w.message for w in w1)

    w2 = audit_proposal_guardrails(
        "## 3. 下一轮对照实验建议方案\n- PA66 70 wt% + GF30 30 wt% + ADP 调整至 25 wt%\n- 避免 Run-02。\n",
        snap,
    )
    assert any(w.code == "formulation_wt_sum_violation" and w.severity == "blocker" and "125" in w.message for w in w2)


def test_p1_6_two_zone_temp_and_causal_superlative_mode_b_guard() -> None:
    snap = compute_project_analysis(_pa66_project(), _pa66_runs_3(), project_id="p1", scope_tag="project:w105_pa66_fr")
    w_zone2 = audit_proposal_guardrails(
        "## 3. 下一轮对照实验建议方案\n- 加工温度区间：320/280 °C\n- 避免 Run-02。\n",
        snap,
    )
    assert any(w.code == "constraint_temp_exceeded" and w.severity == "blocker" and "320" in w.message for w in w_zone2)

    # Pure causal/mechanism questions without top-N count or screening verb stay Mode B.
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

    # Mixed explicit comparator + operator-less objective in Pareto.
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
    # [100, 120] vs = 100 MUST report rel_gap >= 0.19 (NOT 0.0!) even if value_relation == "exact"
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

    # Half-bounded "< 80" (si_lower=None, si_upper=80) MUST NOT outrank or dominate "= 75".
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

    # Direction normalization: " md " and "MD" share the same Pareto condition bucket.
    dir_facts = [
        _mk_fact("g1", "d1", "tensile_strength", 200.0, 200.0, condition_extra_json={"direction": " md "}),
        _mk_fact("g2", "d2", "tensile_strength", 150.0, 150.0, condition_extra_json={"direction": "MD"}),
    ]
    assert _compute_pareto_grade_ids(dir_facts, q_pareto) == ["g1"]


def test_p2_11_doe_rejects_bool_and_nan_condition_values() -> None:
    spec_bad: Any = SimpleNamespace(
        property_name_std="hdt",
        op=">=",
        target_value=200.0,
        target_upper=None,
        unit="°C",
        enum_value=None,
        condition_state="dry",
        priority="must",
        condition_load_mpa=True,  # bool must be ignored safely
        condition_thickness_mm=float("nan"),  # NaN must be ignored safely
        test_standard_family=None,
    )
    runs_bad: Sequence[Any] = [
        SimpleNamespace(
            properties=[
                SimpleNamespace(property_name_std="hdt", condition_state="dry", condition_load_mpa=True, condition_thickness_mm=float("nan"), si_lower=220.0, si_upper=220.0, si_unit="°C", raw_value_str="220", test_standard_raw="ISO 75"),
            ]
        ),
        SimpleNamespace(
            properties=[
                SimpleNamespace(property_name_std="hdt", condition_state="dry", condition_load_mpa="bad", condition_thickness_mm=float("inf"), si_lower=210.0, si_upper=210.0, si_unit="°C", raw_value_str="210", test_standard_raw="ISO 75"),
            ]
        ),
    ]
    extracted = doe_mod._extract_targets(SimpleNamespace(target_spec=[spec_bad]), runs_bad)
    assert len(extracted) == 1
    assert extracted[0].obs_values == (220.0, 210.0)


def test_p2_12_target_range_not_flagged_and_generic_matrix_bullets_audited() -> None:
    snap = compute_project_analysis(_pa66_project(), _pa66_runs_3(), project_id="p1", scope_tag="project:w105_pa66_fr")

    # Target spec narrow range must NOT false-trigger fabricated_exact_prediction_warning.
    ws_target = audit_proposal_guardrails(
        "## 3. 下一轮对照实验建议方案\n- 基于预期目标 135-136 MPa 设计微调实验。\n- 避免 Run-02。\n",
        snap,
    )
    assert not any(w.code == "fabricated_exact_prediction_warning" for w in ws_target)

    # Bulleted broken recipe using generic matrix noun "树脂基体" must STILL be caught.
    ws_generic = audit_proposal_guardrails(
        "## 3. 下一轮对照实验建议方案\n- 树脂基体：50 wt%\n- 玻纤：30 wt%\n- 阻燃剂：30 wt%\n- 避免 Run-02。\n",
        snap,
    )
    assert any(w.code == "formulation_wt_sum_violation" and "110" in w.message for w in ws_generic)


def test_w105_04_real_qwen_plus_mode_d_transcript_and_mode_b_mechanism() -> None:
    from polymer_kb.experiments.advisor import _is_non_recipe_section_heading

    assert _is_non_recipe_section_heading("1. 当前课题进度与目标差距") is True
    assert _is_non_recipe_section_heading("2. 课题历史变量规律与避坑红线") is True
    assert _is_non_recipe_section_heading("谱系变化归因分析（Run-01 → Run-02 → Run-03）") is True
    assert _is_non_recipe_section_heading("4. 优先验证测试项与风险提示") is True
    assert _is_non_recipe_section_heading("方案 1（严守温度红线与约束条件）") is False

    snap = compute_project_analysis(_pa66_project(), _pa66_runs_3(), project_id="p1", scope_tag="project:w105_pa66_fr")

    real_valid = """## 2. 课题历史变量规律与避坑红线
### 谱系变化归因分析（Run-01 → Run-02 → Run-03）
- Run-02 将 ADP 从 12 wt% 提高至 16 wt%，导致脆性断裂。
- 保留 Run-03 全套增韧/相容体系（POE-g-MAH 5 wt% + SMA 1 wt%）。

## 3. 下一轮对照实验建议方案（2~4 组）
> ✅ 所有方案均规避 ADP ≥ 16 wt% blocker；质量分数总和 = **100.0 wt%**
> - PA66 Neat Resin ≥ 49.5 wt%（高于 Run-03 的 48.5 wt%）

### Exp-A：基体微调稳健验证
- 配方：PA66 51.5 wt% + ADP 13 wt% + GF 30 wt% + AO 0.5 wt% + SMA 1 wt% + POE 4 wt%
- 理由：锚定 Run-03 降低 POE 至 4 wt%，使 PA66 基体回升至 51.5 wt%；wt% 总和 = 51.5 + 13 + 30 + 0.5 + 1 + 4 = **100.0 wt%**。
- 避免 Run-02 脆性断裂红线。
"""
    ws_valid = audit_proposal_guardrails(real_valid, snap)
    assert not any(w.code == "formulation_wt_sum_violation" for w in ws_valid)

    # Real broken recipe on `- 配方：` line MUST still trigger blocker!
    real_broken = """## 3. 下一轮对照实验建议方案（2~4 组）
### Exp-B：超配配方
- 配方：PA66 53.5 wt% + ADP 14 wt% + GF 30 wt% + AO 0.5 wt% + POE 5 wt% + SMA 1 wt%
- 避免 Run-02。
"""
    ws_broken = audit_proposal_guardrails(real_broken, snap)
    assert any(
        w.code == "formulation_wt_sum_violation"
        and w.severity == "blocker"
        and "104" in w.message
        for w in ws_broken
    )

    # Conceptual mechanism / trade-off / thickness-dependence queries stay Mode B.
    for q in (
        "What is the trade-off between tensile strength and elongation at break as fiber loading increases in PC composites?",
        "UL94 阻燃等级如何随试样厚度变化？",
        "厚度单位是什么，MD 与 TD 如何区分？",
    ):
        dec = route_query(q)
        assert dec.mode == "B", (q, dec)


def test_w105_04_adversarial_p0_anti_bypass_and_p1_regressions() -> None:
    snap = compute_project_analysis(_pa66_project(), _pa66_runs_3(), project_id="p1", scope_tag="project:w105_pa66_fr")

    # P0-1: explicit scheme subheadings nested under ## 2. MUST be audited even with 红线/历史/对比.
    for heading in (
        "### 方案 1（严守温度红线与约束条件）",
        "### 方案 1（基于历史最优配方优化）",
        "### 方案 1（对比方案）",
    ):
        ws = audit_proposal_guardrails(
            f"## 2. 课题历史变量规律与避坑红线\n{heading}\n- 配方：PA66 60 wt% + GF 50 wt%\n- 避免 Run-02。\n",
            snap,
        )
        assert any(w.code == "formulation_wt_sum_violation" and w.severity == "blocker" for w in ws), heading

    # P0-2: blockquote-wrapped broken recipe MUST be audited.
    ws_bq = audit_proposal_guardrails(
        "## 3. 下一轮对照实验建议方案\n> - 配方：PA66 53.5 wt% + ADP 14 wt% + GF 30 wt% + AO 0.5 wt% + POE 5 wt% + SMA 1 wt%\n- 避免 Run-02。\n",
        snap,
    )
    assert any(w.code == "formulation_wt_sum_violation" and w.severity == "blocker" and "104" in w.message for w in ws_bq)

    # P0-3: rationale-prefixed full recipe AND rationale interrupting multiline recipe MUST be audited.
    ws_rat_full = audit_proposal_guardrails(
        "## 3. 下一轮对照实验建议方案\n- 理由：PA66 53.5 wt% + ADP 14 wt% + GF 30 wt% + AO 0.5 wt% + POE 5 wt% + SMA 1 wt%\n- 避免 Run-02。\n",
        snap,
    )
    assert any(w.code == "formulation_wt_sum_violation" and w.severity == "blocker" and "104" in w.message for w in ws_rat_full)

    ws_rat_mid = audit_proposal_guardrails(
        "## 3. 下一轮对照实验建议方案\n- PA66: 60 wt%\n- 理由：提高强度\n- GF: 50 wt%\n- 避免 Run-02。\n",
        snap,
    )
    assert any(w.code == "formulation_wt_sum_violation" and w.severity == "blocker" and "110" in w.message for w in ws_rat_mid)

    # P0-4: retained historical subsystem followed by adjusted broken recipe MUST be audited.
    ws_retain = audit_proposal_guardrails(
        "## 3. 下一轮对照实验建议方案\n- 保留 Run-03 增韧体系，调整配方为 PA66 60 wt% + ADP 15 wt% + GF 30 wt% + POE 5 wt% + SMA 1 wt%\n- 避免 Run-02。\n",
        snap,
    )
    assert any(w.code == "formulation_wt_sum_violation" and w.severity == "blocker" and "111" in w.message for w in ws_retain)

    # P1-3: fake sum expression claiming 100 wt% MUST NOT be stripped silently.
    ws_fake_sum = audit_proposal_guardrails(
        "## 3. 下一轮对照实验建议方案\n- 配方：PA66 53.5 wt% + ADP 14 wt% + GF 30 wt% + AO 0.5 wt% + POE 5 wt% + SMA 1 wt%（合计 = 53.5 + 14 + 30 + 0.5 + 5 + 1 = 100 wt%）\n- 避免 Run-02。\n",
        snap,
    )
    assert any(w.code == "formulation_wt_sum_violation" and w.severity == "blocker" for w in ws_fake_sum)

    # P1-1: Mode A Pareto screening query with bare "缺口冲击" + "权衡" stays Mode A.
    q_pareto = "筛选拉伸强度与缺口冲击权衡最优的 PA66 牌号"
    dec_p = route_query(q_pareto)
    assert dec_p.mode == "A", dec_p
    parsed_p = parse_structured_query(q_pareto)
    assert parsed_p.compute_pareto is True
    assert {pr.property_name_std for pr in parsed_p.predicates} == {
        "tensile_strength",
        "notched_impact_kj_m2",
    }

