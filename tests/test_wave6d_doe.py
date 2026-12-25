"""Offline unit tests for Wave 6D Track 1: deterministic DoE engine & Mode D fusion."""

from __future__ import annotations

import math

from polymer_kb.experiments.advisor import (
    advise_next_experiment,
    audit_proposal_guardrails,
    render_deterministic_snapshot_brief,
)
from polymer_kb.experiments.analytics import compute_project_analysis
from polymer_kb.experiments.doe import (
    _avoids_blockers,
    _build_blocker_profiles,
    _FactorMeta,
    _from_celsius,
    _to_celsius,
    generate_doe_recommendation,
    render_doe_markdown_section,
)
from polymer_kb.experiments.models import (
    DoeCandidateRun,
    DoeFactorSummary,
    DoeRecommendation,
    ExternalLiteratureRef,
    FormulationComponentInput,
    OutcomeNoteInput,
    ProcessParamInput,
    ProjectSpecInput,
    RunPropertySummary,
    RunSummary,
    TargetSpecItem,
)


def _pa66_fr_demo_project() -> ProjectSpecInput:
    return ProjectSpecInput(
        project_code="pa66_fr_demo",
        title="PA66-GF30 Halogen-Free FR Verification",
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
                property_name_std="hdt",
                op=">=",
                target_value=230.0,
                unit="C",
                condition_state="dry",
                priority="should",
            ),
            TargetSpecItem(
                property_name_std="ul94_rating",
                op="==",
                enum_value="V-0",
                condition_state="unspecified",
                priority="must",
            ),
        ],
        constraints={"max_melt_temp_c": 300, "halogen_free": True},
    )


def _pa66_fr_demo_runs() -> list[RunSummary]:
    return [
        RunSummary(
            run_id="run_d1",
            run_code="Run-01",
            parent_run_code=None,
            run_date="2026-03-01",
            overall_status="partial",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66 Neat Resin", amount_value=57.5, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="Chopped E-Glass Fiber (4.5 mm)", amount_value=30.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="flame_retardant", material_name="Aluminum Diethylphosphinate (ADP)", amount_value=12.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="antioxidant", material_name="Irganox 1098", amount_value=0.5, amount_unit="wt%"),
            ],
            process_params=[
                ProcessParamInput(stage="compounding", param_name_std="melt_temp", raw_value_str="285 C", si_value=285.0, si_unit="C"),
                ProcessParamInput(stage="injection", param_name_std="melt_temp", raw_value_str="290 C", si_value=290.0, si_unit="C"),
            ],
            properties=[
                RunPropertySummary(prop_id="d1", property_name_std="tensile_strength", si_lower=152.0, si_upper=152.0, si_unit="MPa", condition_state="dry"),
                RunPropertySummary(prop_id="d2", property_name_std="notched_impact_kj_m2", si_lower=11.2, si_upper=11.2, si_unit="kJ/m2", condition_state="dry"),
                RunPropertySummary(prop_id="d3", property_name_std="hdt", si_lower=245.0, si_upper=245.0, si_unit="°C", condition_state="dry"),
                RunPropertySummary(prop_id="d4", property_name_std="ul94_rating", enum_value_std="V-1"),
            ],
            outcomes=[
                OutcomeNoteInput(outcome_type="observation", severity="info", summary_text="Mechanical and HDT pass; UL94 V-1 dripping."),
            ],
        ),
        RunSummary(
            run_id="run_d2",
            run_code="Run-02",
            parent_run_code="Run-01",
            run_date="2026-03-04",
            overall_status="failed",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66 Neat Resin", amount_value=53.5, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="Chopped E-Glass Fiber (4.5 mm)", amount_value=30.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="flame_retardant", material_name="Aluminum Diethylphosphinate (ADP)", amount_value=16.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="antioxidant", material_name="Irganox 1098", amount_value=0.5, amount_unit="wt%"),
            ],
            process_params=[
                ProcessParamInput(stage="compounding", param_name_std="melt_temp", raw_value_str="282 C", si_value=282.0, si_unit="C"),
                ProcessParamInput(stage="injection", param_name_std="melt_temp", raw_value_str="288 C", si_value=288.0, si_unit="C"),
            ],
            properties=[
                RunPropertySummary(prop_id="d5", property_name_std="tensile_strength", si_lower=121.0, si_upper=121.0, si_unit="MPa", condition_state="dry"),
                RunPropertySummary(prop_id="d6", property_name_std="notched_impact_kj_m2", si_lower=6.4, si_upper=6.4, si_unit="kJ/m2", condition_state="dry"),
                RunPropertySummary(prop_id="d7", property_name_std="hdt", si_lower=238.0, si_upper=238.0, si_unit="°C", condition_state="dry"),
                RunPropertySummary(prop_id="d8", property_name_std="ul94_rating", enum_value_std="V-0"),
            ],
            outcomes=[
                OutcomeNoteInput(
                    outcome_type="failure_mode",
                    severity="blocker",
                    failure_category="brittle_fracture",
                    summary_text="16 wt% ADP achieved UL94 V-0 but caused severe brittle fracture.",
                ),
            ],
        ),
        RunSummary(
            run_id="run_d3",
            run_code="Run-03",
            parent_run_code="Run-01",
            run_date="2026-03-08",
            overall_status="partial",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66 Neat Resin", amount_value=48.5, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="Chopped E-Glass Fiber (4.5 mm)", amount_value=30.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="flame_retardant", material_name="Aluminum Diethylphosphinate (ADP)", amount_value=15.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="toughener", material_name="POE-g-MAH", amount_value=5.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="compatibilizer", material_name="SMA Compatibilizer", amount_value=1.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="antioxidant", material_name="Irganox 1098", amount_value=0.5, amount_unit="wt%"),
            ],
            process_params=[
                ProcessParamInput(stage="compounding", param_name_std="melt_temp", raw_value_str="285 C", si_value=285.0, si_unit="C"),
                ProcessParamInput(stage="injection", param_name_std="melt_temp", raw_value_str="290 C", si_value=290.0, si_unit="C"),
            ],
            properties=[
                RunPropertySummary(prop_id="d9", property_name_std="tensile_strength", si_lower=133.0, si_upper=133.0, si_unit="MPa", condition_state="dry"),
                RunPropertySummary(prop_id="d10", property_name_std="notched_impact_kj_m2", si_lower=11.8, si_upper=11.8, si_unit="kJ/m2", condition_state="dry"),
                RunPropertySummary(prop_id="d11", property_name_std="hdt", si_lower=232.0, si_upper=232.0, si_unit="°C", condition_state="dry"),
                RunPropertySummary(prop_id="d12", property_name_std="ul94_rating", enum_value_std="V-0"),
            ],
            outcomes=[
                OutcomeNoteInput(outcome_type="observation", severity="info", summary_text="V-0 and impact pass; tensile 2 MPa short."),
            ],
        ),
    ]


def test_insufficient_data_zero_and_one_run_and_no_variance() -> None:
    proj = _pa66_fr_demo_project()

    empty_snap = compute_project_analysis(proj, [], project_id="p0", scope_tag="project:pa66_fr_demo")
    doe0 = generate_doe_recommendation(empty_snap)
    assert isinstance(doe0, DoeRecommendation)
    assert doe0.method == "insufficient_data"
    assert doe0.confidence == "low"
    assert doe0.n_runs_used == 0
    assert doe0.candidates == []

    one_run_snap = compute_project_analysis(proj, _pa66_fr_demo_runs()[:1], project_id="p1", scope_tag="project:pa66_fr_demo")
    doe1 = generate_doe_recommendation(one_run_snap)
    assert doe1.method == "insufficient_data"
    assert doe1.confidence == "low"
    assert doe1.n_runs_used == 1
    assert doe1.candidates == []

    # Two identical runs -> zero variance -> insufficient_data
    dup_r2 = _pa66_fr_demo_runs()[0].model_copy(update={"run_id": "r2_dup", "run_code": "Run-02"})
    dup_snap = compute_project_analysis(proj, [_pa66_fr_demo_runs()[0], dup_r2], project_id="p2", scope_tag="project:pa66_fr_demo")
    doe_dup = generate_doe_recommendation(dup_snap)
    assert doe_dup.method == "insufficient_data"
    assert doe_dup.candidates == []

    # Aborted runs excluded from n_runs_used
    aborted_r2 = _pa66_fr_demo_runs()[1].model_copy(update={"overall_status": "aborted"})
    abort_snap = compute_project_analysis(proj, [_pa66_fr_demo_runs()[0], aborted_r2], project_id="p3", scope_tag="project:pa66_fr_demo")
    doe_abort = generate_doe_recommendation(abort_snap)
    assert doe_abort.method == "insufficient_data"
    assert doe_abort.n_runs_used == 1


def test_pa66_fr_demo_orthogonal_conservation_blocker_and_temp_guardrails() -> None:
    snap = compute_project_analysis(
        _pa66_fr_demo_project(),
        _pa66_fr_demo_runs(),
        project_id="prj_demo",
        scope_tag="project:pa66_fr_demo",
    )
    doe = generate_doe_recommendation(snap, max_candidates=4)
    assert doe.method in {"orthogonal_l4", "orthogonal_l8", "orthogonal_l9", "steepest_ascent"}
    assert doe.confidence == "low"
    assert doe.n_runs_used == 3
    assert len(doe.active_factors) >= 2
    assert 1 <= len(doe.candidates) <= 4
    assert all(isinstance(f, DoeFactorSummary) for f in doe.active_factors)
    assert all(isinstance(c, DoeCandidateRun) for c in doe.candidates)

    for idx, cand in enumerate(doe.candidates, start=1):
        assert cand.candidate_code == f"DoE-{idx:02d}"
        assert cand.wt_sum_ok is True
        assert abs(sum(cand.formulation_wt_pct.values()) - 100.0) <= 0.05
        assert all(v >= 0.0 for v in cand.formulation_wt_pct.values())
        assert cand.formulation_wt_pct["PA66 Neat Resin"] >= 5.0
        assert cand.avoids_blockers is True
        # Must NOT repeat Run-02 blocker ADP 16 wt%
        adp = cand.formulation_wt_pct.get("Aluminum Diethylphosphinate (ADP)", 0.0)
        assert adp < 15.5
        # Respect max_melt_temp_c = 300
        for pkey, pval in cand.process_settings.items():
            if "temp" in pkey:
                assert pval <= 300.0
        assert 0.0 <= cand.desirability_score <= 1.0
        assert math.isfinite(cand.desirability_score)

    # Explicit method overrides work cleanly
    for forced in ("orthogonal_l4", "orthogonal_l9", "orthogonal_l8"):
        forced_doe = generate_doe_recommendation(snap, method=forced, max_candidates=3)
        assert forced_doe.method == forced
        assert 1 <= len(forced_doe.candidates) <= 3

    # Temperature constraint clamping when historical run exceeds limit
    tight_proj = _pa66_fr_demo_project().model_copy(update={"constraints": {"max_melt_temp_c": 284}})
    tight_snap = compute_project_analysis(tight_proj, _pa66_fr_demo_runs(), project_id="p_t", scope_tag="project:pa66_fr_demo")
    tight_doe = generate_doe_recommendation(tight_snap)
    for cand in tight_doe.candidates:
        for pkey, pval in cand.process_settings.items():
            if "temp" in pkey:
                assert pval <= 284.0


def test_six_run_synthetic_rsm_ccd_optimum_and_determinism() -> None:
    proj = ProjectSpecInput(
        project_code="rsm_opt_demo",
        title="Quadratic RSM Optimum Verification",
        polymer_family="PA66",
        target_spec=[
            TargetSpecItem(
                property_name_std="tensile_strength",
                op=">=",
                target_value=145.0,
                unit="MPa",
                condition_state="dry",
                priority="must",
            ),
            TargetSpecItem(
                property_name_std="notched_impact_kj_m2",
                op=">=",
                target_value=13.0,
                unit="kJ/m2",
                condition_state="dry",
                priority="must",
            ),
        ],
        constraints={"max_melt_temp_c": 290},
    )

    # True quadratic peak around ADP=12, POE=5 (2 factors -> rsm_ccd on 6 runs)
    points = [
        ("Run-01", 8.0, 2.0),
        ("Run-02", 16.0, 2.0),
        ("Run-03", 8.0, 8.0),
        ("Run-04", 16.0, 8.0),
        ("Run-05", 12.0, 5.0),
        ("Run-06", 12.0, 3.0),
    ]
    runs: list[RunSummary] = []
    for idx, (code, adp, poe) in enumerate(points, start=1):
        matrix = round(100.0 - 30.0 - adp - poe, 2)
        tensile = 152.0 - 0.9 * (adp - 12.0) ** 2 - 0.8 * (poe - 5.0) ** 2
        impact = 14.5 - 0.25 * (adp - 12.0) ** 2 - 0.3 * (poe - 5.0) ** 2
        runs.append(
            RunSummary(
                run_id=f"r_{idx}",
                run_code=code,
                run_date=f"2026-04-0{idx}",
                overall_status="completed",
                formulation=[
                    FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=matrix, amount_unit="wt%"),
                    FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30.0, amount_unit="wt%"),
                    FormulationComponentInput(component_role="flame_retardant", material_name="ADP", amount_value=adp, amount_unit="wt%"),
                    FormulationComponentInput(component_role="toughener", material_name="POE", amount_value=poe, amount_unit="wt%"),
                ],
                properties=[
                    RunPropertySummary(prop_id=f"t_{idx}", property_name_std="tensile_strength", si_lower=tensile, si_upper=tensile, si_unit="MPa", condition_state="dry"),
                    RunPropertySummary(prop_id=f"i_{idx}", property_name_std="notched_impact_kj_m2", si_lower=impact, si_upper=impact, si_unit="kJ/m2", condition_state="dry"),
                ],
            )
        )

    snap = compute_project_analysis(proj, runs, project_id="prj_rsm", scope_tag="project:rsm_opt_demo")
    doe1 = generate_doe_recommendation(snap, max_candidates=4)
    doe2 = generate_doe_recommendation(snap, max_candidates=4)

    assert doe1.model_dump_json() == doe2.model_dump_json()
    assert doe1.method == "rsm_ccd"
    assert doe1.confidence in {"low", "medium"}
    assert doe1.loocv_r2 is not None
    assert doe1.n_runs_used == 6
    assert len(doe1.candidates) == 4

    best = doe1.candidates[0]
    # W14-B: honest joint_pof (no 1/n_targets root inflation) + observation noise variance
    # yields ~0.71 instead of overconfident >=0.9 on 6-sample data, while still locating optimum.
    assert best.desirability_score >= 0.65
    assert 10.0 <= best.formulation_wt_pct["ADP"] <= 14.0
    assert 3.5 <= best.formulation_wt_pct["POE"] <= 6.5
    assert abs(sum(best.formulation_wt_pct.values()) - 100.0) <= 0.05


def test_four_factor_orthogonal_l8_and_ul94_enum_and_single_factor_steepest() -> None:
    proj = ProjectSpecInput(
        project_code="four_factor_ul94",
        title="Four-Factor UL94 Desirability",
        polymer_family="PA66",
        target_spec=[
            TargetSpecItem(property_name_std="ul94_rating", op=">=", enum_value="V-0", priority="must"),
            TargetSpecItem(property_name_std="water_absorption_24h", op="<=", target_value=1.0, unit="%", priority="should"),
        ],
    )
    rows = [
        ("Run-01", 10.0, 2.0, 0.5, 260.0, "HB", 1.5),
        ("Run-02", 14.0, 2.0, 1.0, 270.0, "V-1", 1.2),
        ("Run-03", 10.0, 6.0, 1.0, 270.0, "V-2", 1.3),
        ("Run-04", 14.0, 6.0, 0.5, 260.0, "V-0", 0.9),
        ("Run-05", 16.0, 4.0, 1.5, 275.0, "5VB", 0.8),
        ("Run-06", 12.0, 4.0, 0.5, 265.0, "V-1", 1.1),
        ("Run-07", 15.0, 5.0, 1.2, 268.0, "V-0", 0.95),
        ("Run-08", 13.0, 3.0, 0.8, 262.0, "V-1", 1.15),
    ]
    runs = []
    for idx, (code, adp, poe, compat, temp, ul94, wa) in enumerate(rows, start=1):
        matrix = round(100.0 - 30.0 - adp - poe - compat, 2)
        runs.append(
            RunSummary(
                run_id=f"f_{idx}",
                run_code=code,
                run_date=f"2026-05-0{idx}",
                overall_status="completed",
                formulation=[
                    FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=matrix, amount_unit="wt%"),
                    FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30.0, amount_unit="wt%"),
                    FormulationComponentInput(component_role="flame_retardant", material_name="ADP", amount_value=adp, amount_unit="wt%"),
                    FormulationComponentInput(component_role="toughener", material_name="POE", amount_value=poe, amount_unit="wt%"),
                    FormulationComponentInput(component_role="compatibilizer", material_name="SMA", amount_value=compat, amount_unit="wt%"),
                ],
                process_params=[
                    ProcessParamInput(stage="compounding", param_name_std="barrel_temp_c", raw_value_str=f"{temp} C", si_value=temp, si_unit="°C"),
                ],
                properties=[
                    RunPropertySummary(prop_id=f"u_{idx}", property_name_std="ul94_rating", enum_value_std=ul94),
                    RunPropertySummary(prop_id=f"w_{idx}", property_name_std="water_absorption_24h", si_lower=wa, si_upper=wa, si_unit="%"),
                ],
            )
        )

    snap = compute_project_analysis(proj, runs, project_id="prj_4f", scope_tag="project:four_factor_ul94")
    doe = generate_doe_recommendation(snap, max_candidates=6)
    assert doe.method == "orthogonal_l8"
    assert doe.confidence in {"low", "medium"}
    assert doe.n_runs_used == 8
    assert len(doe.active_factors) == 4
    adp_factor = next(f for f in doe.active_factors if "ADP" in f.label)
    assert adp_factor.sensitivity_by_target["ul94_rating"] > 0.0
    assert adp_factor.sensitivity_by_target["water_absorption_24h"] < 0.0
    assert len(doe.candidates) == 6
    assert all(c.wt_sum_ok for c in doe.candidates)

    # Single active factor -> steepest_ascent
    single_runs = [
        RunSummary(
            run_id="s1",
            run_code="Run-01",
            overall_status="completed",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=90.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="flame_retardant", material_name="ADP", amount_value=10.0, amount_unit="wt%"),
            ],
            properties=[RunPropertySummary(prop_id="su1", property_name_std="ul94_rating", enum_value_std="HB")],
        ),
        RunSummary(
            run_id="s2",
            run_code="Run-02",
            overall_status="completed",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=86.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="flame_retardant", material_name="ADP", amount_value=14.0, amount_unit="wt%"),
            ],
            properties=[RunPropertySummary(prop_id="su2", property_name_std="ul94_rating", enum_value_std="V-0")],
        ),
    ]
    single_snap = compute_project_analysis(proj, single_runs, project_id="p_s", scope_tag="project:four_factor_ul94")
    single_doe = generate_doe_recommendation(single_snap, max_candidates=10)
    assert single_doe.method == "steepest_ascent"
    assert len(single_doe.candidates) <= 8
    assert all(c.wt_sum_ok for c in single_doe.candidates)


def test_mode_d_fusion_and_zero_false_positive_guardrails() -> None:
    snap = compute_project_analysis(
        _pa66_fr_demo_project(),
        _pa66_fr_demo_runs(),
        project_id="prj_demo",
        scope_tag="project:pa66_fr_demo",
    )
    refs = [
        ExternalLiteratureRef(
            doc_id="doc_lit_01",
            block_id="blk_09",
            page_no=3,
            file_name="pa66_toughen.pdf",
            excerpt="Compatibilizer improves dispersion at lower ADP loading.",
        )
    ]

    # Backward compatibility: render_deterministic_snapshot_brief without doe_recommendation
    brief_plain = render_deterministic_snapshot_brief(snap, refs)
    assert "## 5. 确定性统计 DoE 数值建议" not in brief_plain

    # Standalone DoE section check
    doe = generate_doe_recommendation(snap)
    md = render_doe_markdown_section(doe)
    assert "## 5. 确定性统计 DoE 数值建议" in md
    assert "DoE-01" in md
    assert "预计达到" not in md

    # Zero-LLM Mode D fallback includes DoE section and produces ZERO guardrail warnings!
    fallback = advise_next_experiment(
        snap,
        "如何优化 PA66 阻燃与拉伸强度平衡？",
        literature_search_fn=lambda _q: refs,
        synthesize_fn=None,
    )
    assert fallback.abstained is False
    assert fallback.doe_recommendation is not None
    assert fallback.doe_recommendation.n_runs_used == 3
    assert "## 5. 确定性统计 DoE 数值建议" in fallback.proposal_text
    assert fallback.guardrail_warnings == [], f"Unexpected warnings: {fallback.guardrail_warnings}"

    # Verify explicit audit call on deterministic brief with DoE section has ZERO warnings
    brief_with_doe = render_deterministic_snapshot_brief(snap, refs, doe_recommendation=doe)
    assert audit_proposal_guardrails(brief_with_doe, snap) == []

    # Full Mode D call passes DoE section into synthesize_fn user_prompt and attaches doe_recommendation
    captured_prompt: dict[str, str] = {}

    def _mock_synth(_sys: str, user_prompt: str) -> str:
        captured_prompt["user"] = user_prompt
        return (
            "## 1. 当前课题进度与目标差距\n"
            "- [Run-03] 实测拉伸强度 133 MPa，距 >= 135 MPa 差 2 MPa。\n\n"
            "## 2. 课题历史变量规律与避坑红线\n"
            "- 避免 [Run-02] 脆断红线。\n\n"
            "## 3. 下一轮对照实验建议方案（2~4 组）\n"
            "### 方案 1\n"
            "- PA66 49.5 wt% + GF30 30 wt% + ADP 14 wt% + POE-g-MAH 5 wt% + SMA 1 wt% + Irganox 1098 0.5 wt%（[课题内推]）。\n\n"
            "## 4. 优先验证测试项与风险提示\n"
            "- 复测干态拉伸强度、缺口冲击与 UL94。\n"
        )

    full = advise_next_experiment(
        snap,
        "结合 DoE 给出下一轮方案",
        literature_search_fn=lambda _q: refs,
        synthesize_fn=_mock_synth,
    )
    assert full.doe_recommendation is not None
    assert "## 5. 确定性统计 DoE 数值建议" in captured_prompt["user"]
    assert full.guardrail_warnings == []


def test_p1_3_mixed_wt_and_phr_normalization_and_incompatible_unit_skip() -> None:
    proj = ProjectSpecInput(
        project_code="mixed_units_demo",
        title="Mixed wt% and phr Formulation Normalization",
        polymer_family="PA66",
        target_spec=[
            TargetSpecItem(
                property_name_std="tensile_strength",
                op=">=",
                target_value=140.0,
                unit="MPa",
                condition_state="dry",
                priority="must",
            ),
        ],
    )

    # Run-01: 70 wt% PA66 + 30 wt% GF; Run-02: 100 phr PA66 + 42.86 phr GF (~30.0 wt% GF).
    # Without normalization, Run-02 would fabricate GF=0.0 wt% and bogus sensitivity.
    runs_wt_phr = [
        RunSummary(
            run_id="mu1",
            run_code="Run-01",
            run_date="2026-06-01",
            overall_status="completed",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=70.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="GF", amount_value=30.0, amount_unit="wt%"),
            ],
            process_params=[
                ProcessParamInput(stage="compounding", param_name_std="melt_temp", raw_value_str="280 C", si_value=280.0, si_unit="°C"),
            ],
            properties=[
                RunPropertySummary(prop_id="mp1", property_name_std="tensile_strength", si_lower=140.0, si_upper=140.0, si_unit="MPa", condition_state="dry"),
            ],
        ),
        RunSummary(
            run_id="mu2",
            run_code="Run-02",
            run_date="2026-06-02",
            overall_status="completed",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=100.0, amount_unit="phr"),
                FormulationComponentInput(component_role="filler", material_name="GF", amount_value=42.86, amount_unit="phr"),
            ],
            process_params=[
                ProcessParamInput(stage="compounding", param_name_std="melt_temp", raw_value_str="290 C", si_value=290.0, si_unit="°C"),
            ],
            properties=[
                RunPropertySummary(prop_id="mp2", property_name_std="tensile_strength", si_lower=142.0, si_upper=142.0, si_unit="MPa", condition_state="dry"),
            ],
        ),
    ]
    snap = compute_project_analysis(proj, runs_wt_phr, project_id="p_mu", scope_tag="project:mixed_units_demo")
    doe = generate_doe_recommendation(snap)
    assert any("phr" in n and "wt%" in n for n in doe.notes)
    # GF has ~0 variance after normalization -> must NOT appear as active factor!
    assert all(f.factor_key != "form:GF" for f in doe.active_factors)
    assert doe.candidates
    for cand in doe.candidates:
        assert abs(cand.formulation_wt_pct["GF"] - 30.0) <= 0.05
        assert abs(cand.formulation_wt_pct["PA66"] - 70.0) <= 0.05

    # Incompatible unit (mol%) must be skipped, NEVER fabricated as 0.0 wt%.
    runs_with_mol = [
        RunSummary(
            run_id="mi1",
            run_code="Run-01",
            run_date="2026-06-01",
            overall_status="completed",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=75.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="GF", amount_value=25.0, amount_unit="wt%"),
            ],
            properties=[
                RunPropertySummary(prop_id="ip1", property_name_std="tensile_strength", si_lower=135.0, si_upper=135.0, si_unit="MPa", condition_state="dry"),
            ],
        ),
        RunSummary(
            run_id="mi2",
            run_code="Run-02",
            run_date="2026-06-02",
            overall_status="completed",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=65.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="GF", amount_value=35.0, amount_unit="wt%"),
            ],
            properties=[
                RunPropertySummary(prop_id="ip2", property_name_std="tensile_strength", si_lower=155.0, si_upper=155.0, si_unit="MPa", condition_state="dry"),
            ],
        ),
        RunSummary(
            run_id="mi3",
            run_code="Run-03",
            run_date="2026-06-03",
            overall_status="completed",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=50.0, amount_unit="mol%"),
                FormulationComponentInput(component_role="filler", material_name="GF", amount_value=50.0, amount_unit="mol%"),
            ],
            properties=[
                RunPropertySummary(prop_id="ip3", property_name_std="tensile_strength", si_lower=180.0, si_upper=180.0, si_unit="MPa", condition_state="dry"),
            ],
        ),
    ]
    snap_mol = compute_project_analysis(proj, runs_with_mol, project_id="p_mi", scope_tag="project:mixed_units_demo")
    doe_mol = generate_doe_recommendation(snap_mol)
    gf_factor = next(f for f in doe_mol.active_factors if f.factor_key == "form:GF")
    assert gf_factor.observed_min == 25.0
    assert gf_factor.observed_max == 35.0
    assert gf_factor.sensitivity_by_target["tensile_strength:dry"] > 0.0
    assert any("1" in n and "不兼容" in n for n in doe_mol.notes)
    assert all(c.formulation_wt_pct["GF"] >= 25.0 for c in doe_mol.candidates)


def test_p1_4_temp_units_constant_clamp_and_5factor_rsm_ccd() -> None:
    assert abs((_to_celsius(583.15, "K") or 0.0) - 310.0) < 1e-6
    assert abs((_to_celsius(560.0, "°F") or 0.0) - 293.333333) < 1e-4
    assert abs((_to_celsius(295.0, "degC") or 0.0) - 295.0) < 1e-6
    assert abs(_from_celsius(280.0, "K") - 553.15) < 1e-6
    assert abs(_from_celsius(280.0, "°F") - 536.0) < 1e-6

    # 1) K, °F, degC varying parameters must all be clamped <= 280 °C in native units.
    for unit, lo_val, hi_val, expected_max in (
        ("K", 543.15, 583.15, 553.15),
        ("°F", 518.0, 560.0, 536.0),
        ("degC", 270.0, 295.0, 280.0),
    ):
        proj = ProjectSpecInput(
            project_code=f"temp_{unit}",
            title="Temperature Unit Guardrail",
            polymer_family="PA66",
            target_spec=[
                TargetSpecItem(property_name_std="tensile_strength", op=">=", target_value=140.0, unit="MPa", priority="must"),
            ],
            constraints={"max_melt_temp_c": 280},
        )
        runs = [
            RunSummary(
                run_id="t1",
                run_code="Run-01",
                run_date="2026-07-01",
                overall_status="completed",
                formulation=[FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=100.0, amount_unit="wt%")],
                process_params=[
                    ProcessParamInput(stage="compounding", param_name_std="melt_temp", raw_value_str=f"{lo_val} {unit}", si_value=lo_val, si_unit=unit),
                ],
                properties=[RunPropertySummary(prop_id="tp1", property_name_std="tensile_strength", si_lower=138.0, si_upper=138.0, si_unit="MPa")],
            ),
            RunSummary(
                run_id="t2",
                run_code="Run-02",
                run_date="2026-07-02",
                overall_status="completed",
                formulation=[FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=100.0, amount_unit="wt%")],
                process_params=[
                    ProcessParamInput(stage="compounding", param_name_std="melt_temp", raw_value_str=f"{hi_val} {unit}", si_value=hi_val, si_unit=unit),
                ],
                properties=[RunPropertySummary(prop_id="tp2", property_name_std="tensile_strength", si_lower=150.0, si_upper=150.0, si_unit="MPa")],
            ),
        ]
        snap = compute_project_analysis(proj, runs, project_id=f"p_{unit}", scope_tag=f"project:temp_{unit}")
        doe = generate_doe_recommendation(snap)
        assert doe.candidates, f"Expected candidates for unit={unit}"
        for cand in doe.candidates:
            temp_val = cand.process_settings["compounding.melt_temp"]
            assert temp_val <= expected_max + 1e-6, f"{unit}: {temp_val} > {expected_max}"
            temp_c = _to_celsius(temp_val, unit)
            assert temp_c is not None and temp_c <= 280.0 + 1e-4

    # 2) Constant (non-varying) high temperature must also be clamped with a note.
    const_proj = ProjectSpecInput(
        project_code="const_temp",
        title="Constant High Temp Clamp",
        polymer_family="PA66",
        target_spec=[
            TargetSpecItem(property_name_std="tensile_strength", op=">=", target_value=140.0, unit="MPa", priority="must"),
        ],
        constraints={"max_melt_temp_c": 280},
    )
    const_runs = [
        RunSummary(
            run_id="c1",
            run_code="Run-01",
            run_date="2026-07-01",
            overall_status="completed",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=80.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="GF", amount_value=20.0, amount_unit="wt%"),
            ],
            process_params=[
                ProcessParamInput(stage="compounding", param_name_std="melt_temp", raw_value_str="290 C", si_value=290.0, si_unit="°C"),
            ],
            properties=[RunPropertySummary(prop_id="cp1", property_name_std="tensile_strength", si_lower=135.0, si_upper=135.0, si_unit="MPa")],
        ),
        RunSummary(
            run_id="c2",
            run_code="Run-02",
            run_date="2026-07-02",
            overall_status="completed",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=70.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="GF", amount_value=30.0, amount_unit="wt%"),
            ],
            process_params=[
                ProcessParamInput(stage="compounding", param_name_std="melt_temp", raw_value_str="290 C", si_value=290.0, si_unit="°C"),
            ],
            properties=[RunPropertySummary(prop_id="cp2", property_name_std="tensile_strength", si_lower=150.0, si_upper=150.0, si_unit="MPa")],
        ),
    ]
    const_snap = compute_project_analysis(const_proj, const_runs, project_id="p_const", scope_tag="project:const_temp")
    const_doe = generate_doe_recommendation(const_snap)
    assert const_doe.candidates
    assert all(c.process_settings["compounding.melt_temp"] <= 280.0 for c in const_doe.candidates)
    assert any("280" in n and "钳位" in n for n in const_doe.notes)

    # 3) 5-factor rsm_ccd with high-temp baseline (non-top-3 temp factor at 310 °C, limit 280 °C)
    # must NOT drop all candidates to 0.
    rsm5_proj = ProjectSpecInput(
        project_code="rsm5_temp",
        title="5-Factor RSM High-Temp Baseline",
        polymer_family="PA66",
        target_spec=[
            TargetSpecItem(property_name_std="tensile_strength", op=">=", target_value=145.0, unit="MPa", priority="must"),
        ],
        constraints={"max_melt_temp_c": 280},
    )
    rsm5_rows = [
        ("Run-01", 20.0, 2.0, 0.5, 250.0, 260.0, 120.0),
        ("Run-02", 25.0, 4.0, 1.0, 280.0, 265.0, 130.0),
        ("Run-03", 30.0, 6.0, 1.5, 320.0, 270.0, 140.0),
        ("Run-04", 35.0, 8.0, 2.0, 350.0, 275.0, 150.0),
        ("Run-05", 40.0, 10.0, 2.5, 380.0, 310.0, 165.0),  # highest TS -> baseline with 310 C!
        ("Run-06", 28.0, 5.0, 1.2, 300.0, 268.0, 136.0),
    ]
    rsm5_runs = []
    for idx, (code, gf, poe, sma, rpm, temp, ts) in enumerate(rsm5_rows, start=1):
        matrix = round(100.0 - gf - poe - sma, 2)
        rsm5_runs.append(
            RunSummary(
                run_id=f"r5_{idx}",
                run_code=code,
                run_date=f"2026-07-1{idx}",
                overall_status="completed",
                formulation=[
                    FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=matrix, amount_unit="wt%"),
                    FormulationComponentInput(component_role="filler", material_name="GF", amount_value=gf, amount_unit="wt%"),
                    FormulationComponentInput(component_role="toughener", material_name="POE", amount_value=poe, amount_unit="wt%"),
                    FormulationComponentInput(component_role="compatibilizer", material_name="SMA", amount_value=sma, amount_unit="wt%"),
                ],
                process_params=[
                    ProcessParamInput(stage="compounding", param_name_std="screw_rpm", raw_value_str=f"{rpm} rpm", si_value=rpm, si_unit="rpm"),
                    ProcessParamInput(stage="compounding", param_name_std="melt_temp", raw_value_str=f"{temp} C", si_value=temp, si_unit="°C"),
                ],
                properties=[
                    RunPropertySummary(prop_id=f"r5p_{idx}", property_name_std="tensile_strength", si_lower=ts, si_upper=ts, si_unit="MPa"),
                ],
            )
        )
    rsm5_snap = compute_project_analysis(rsm5_proj, rsm5_runs, project_id="p_rsm5", scope_tag="project:rsm5_temp")
    rsm5_doe = generate_doe_recommendation(rsm5_snap, method="rsm_ccd", max_candidates=4)
    assert rsm5_doe.method == "rsm_ccd"
    assert len(rsm5_doe.candidates) >= 1
    assert all(c.process_settings["compounding.melt_temp"] <= 280.0 for c in rsm5_doe.candidates)


def test_p1_5_phr_only_blocker_additive_rule1() -> None:
    proj = ProjectSpecInput(
        project_code="phr_blocker_demo",
        title="phr-Only Blocker Rule 1",
        polymer_family="EP",
        target_spec=[
            TargetSpecItem(property_name_std="tensile_strength", op=">=", target_value=80.0, unit="MPa", priority="must"),
        ],
    )
    runs = [
        RunSummary(
            run_id="ph1",
            run_code="Run-01",
            run_date="2026-08-01",
            overall_status="partial",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="Epoxy", amount_value=100.0, amount_unit="phr"),
                FormulationComponentInput(component_role="catalyst", material_name="Cat", amount_value=1.0, amount_unit="phr"),
            ],
            properties=[RunPropertySummary(prop_id="pp1", property_name_std="tensile_strength", si_lower=72.0, si_upper=72.0, si_unit="MPa")],
        ),
        RunSummary(
            run_id="ph2",
            run_code="Run-02",
            run_date="2026-08-02",
            overall_status="failed",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="Epoxy", amount_value=100.0, amount_unit="phr"),
                FormulationComponentInput(component_role="catalyst", material_name="Cat", amount_value=3.0, amount_unit="phr"),
            ],
            properties=[RunPropertySummary(prop_id="pp2", property_name_std="tensile_strength", si_lower=50.0, si_upper=50.0, si_unit="MPa")],
            outcomes=[
                OutcomeNoteInput(
                    outcome_type="failure_mode",
                    severity="blocker",
                    failure_category="exotherm",
                    summary_text="Cat 3.0 phr caused runaway exotherm.",
                ),
            ],
        ),
        RunSummary(
            run_id="ph3",
            run_code="Run-03",
            run_date="2026-08-03",
            overall_status="partial",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="Epoxy", amount_value=100.0, amount_unit="phr"),
                FormulationComponentInput(component_role="catalyst", material_name="Cat", amount_value=2.6, amount_unit="phr"),
            ],
            properties=[RunPropertySummary(prop_id="pp3", property_name_std="tensile_strength", si_lower=85.0, si_upper=85.0, si_unit="MPa")],
        ),
    ]
    snap = compute_project_analysis(proj, runs, project_id="p_phr", scope_tag="project:phr_blocker_demo")

    # Direct Rule-1 verification when Cat=2.6 phr is NOT in safe_amts (e.g. only Run-01 safe + Run-02 blocker)
    two_run_snap = compute_project_analysis(proj, runs[:2], project_id="p_phr2", scope_tag="project:phr_blocker_demo")
    blocker_profiles, additive_rules = _build_blocker_profiles(two_run_snap, {"Run-02"}, "phr", "Epoxy")
    assert additive_rules, "Expected phr blocker additive rule for Cat"
    cat_factor = _FactorMeta(
        factor_key="form:Cat",
        factor_kind="formulation",
        label="Cat (phr)",
        unit="phr",
        material_name="Cat",
    )
    assert (
        _avoids_blockers(
            {"form:Cat": 2.6},
            {},  # empty formulation_wt_pct on phr-only project!
            blocker_profiles,
            additive_rules,
            [cat_factor],
            baseline_form={"Epoxy": 100.0, "Cat": 1.0},
        )
        is False
    )
    assert (
        _avoids_blockers(
            {"form:Cat": 1.0},
            {},
            blocker_profiles,
            additive_rules,
            [cat_factor],
            baseline_form={"Epoxy": 100.0, "Cat": 1.0},
        )
        is True
    )

    # Full DoE recommendation on two-run phr project avoids proposing Cat >= 2.5 phr.
    doe_two = generate_doe_recommendation(two_run_snap)
    assert doe_two.candidates
    for cand in doe_two.candidates:
        assert cand.avoids_blockers is True
        assert cand.factor_settings["form:Cat"] < 2.5

    # Even with Run-03 present, if Run-03 were marked failed/blocker or absent, 2.6 is never safe.
    # Here Run-03 has safe Cat=2.6, verify two_run_snap strictly filters it and 3-run stays valid.
    doe_three = generate_doe_recommendation(snap)
    assert doe_three.candidates
