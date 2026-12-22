"""Offline unit tests for Wave 7A Track 2: Pareto feasibility, analytics bug fixes & guardrails."""

from __future__ import annotations

from typing import Any, Self

from polymer_kb.experiments.advisor import (
    _derive_material_aliases,
    audit_proposal_guardrails,
    build_external_literature_query,
    render_deterministic_snapshot_brief,
)
from polymer_kb.experiments.analytics import (
    compute_project_analysis,
    load_project_snapshot,
)
from polymer_kb.experiments.models import (
    ExperimentRunInput,
    ExperimentWorkbook,
    FormulationComponentInput,
    OutcomeNoteInput,
    ProcessParamInput,
    ProjectSpecInput,
    RunPropertySummary,
    RunSummary,
    TargetSpecItem,
    validate_workbook,
)


def _pa66_fr_demo_project() -> ProjectSpecInput:
    """Mirror the exact target_spec and constraints of pa66_fr_demo."""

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
    """Mirror the exact 3-run structure of pa66_fr_demo."""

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


def test_pareto_illusion_detected_and_literature_targets_bottleneck() -> None:
    snapshot = compute_project_analysis(
        _pa66_fr_demo_project(),
        _pa66_fr_demo_runs(),
        project_id="prj_demo",
        scope_tag="project:pa66_fr_demo",
    )

    # Individually every target is met across different runs...
    assert all(g.met for g in snapshot.target_gaps)
    # ...but NO single run satisfies all 3 must targets simultaneously!
    assert snapshot.joint_feasible is False
    assert snapshot.joint_best_run_code == "Run-03"
    assert snapshot.joint_must_met_count == 2
    assert snapshot.joint_must_total == 3
    assert "Pareto" in snapshot.joint_summary
    assert "Run-03" in snapshot.joint_summary
    assert "tensile_strength" in snapshot.joint_summary
    assert "2/3" in snapshot.joint_summary

    # Brief must prominently show joint feasibility above target gaps.
    brief = render_deterministic_snapshot_brief(snapshot, [])
    jf_idx = brief.index("### 联合达标状态 (Joint Feasibility)")
    tg_idx = brief.index("### 单项指标差距 (Target Gaps)")
    assert jf_idx < tg_idx
    assert "Run-03" in brief[jf_idx:tg_idx]
    assert "2/3" in brief[jf_idx:tg_idx]

    # External literature query must STILL target tensile_strength (Run-03 bottleneck)!
    lit_query = build_external_literature_query(snapshot, "下一轮如何优化？")
    assert "tensile strength" in lit_query
    assert "拉伸强度" in lit_query


def test_joint_feasible_true_when_single_run_meets_all_must_targets() -> None:
    runs = _pa66_fr_demo_runs()
    # Bump Run-03 tensile to 136 MPa so Run-03 satisfies all 3 must targets simultaneously.
    runs[2].properties[0].si_lower = 136.0
    runs[2].properties[0].si_upper = 136.0
    snapshot = compute_project_analysis(
        _pa66_fr_demo_project(),
        runs,
        project_id="prj_demo",
        scope_tag="project:pa66_fr_demo",
    )
    assert snapshot.joint_feasible is True
    assert snapshot.joint_best_run_code == "Run-03"
    assert snapshot.joint_must_met_count == 3
    assert snapshot.joint_must_total == 3


def test_ul94_exact_and_upper_bound_enum_sorting() -> None:
    project_eq = ProjectSpecInput(
        project_code="ul94_eq_test",
        title="UL94 Exact Match",
        polymer_family="PA66",
        target_spec=[
            TargetSpecItem(property_name_std="ul94_rating", op="==", enum_value="V-0", priority="must"),
        ],
    )
    runs = [
        RunSummary(
            run_id="r1",
            run_code="Run-01",
            overall_status="completed",
            properties=[RunPropertySummary(prop_id="p1", property_name_std="ul94_rating", enum_value_std="5VA")],
        ),
        RunSummary(
            run_id="r2",
            run_code="Run-02",
            overall_status="completed",
            properties=[RunPropertySummary(prop_id="p2", property_name_std="ul94_rating", enum_value_std="V-0")],
        ),
    ]
    snap_eq = compute_project_analysis(project_eq, runs, project_id="p", scope_tag="project:ul94_eq_test")
    gap_eq = snap_eq.target_gaps[0]
    assert gap_eq.met is True
    assert gap_eq.best_run_code == "Run-02"
    assert gap_eq.best_value_display == "V-0"
    assert snap_eq.joint_feasible is True

    # Upper bound <= V-1 should pick compliant V-1/V-2 rather than failing with 5VA.
    project_le = ProjectSpecInput(
        project_code="ul94_le_test",
        title="UL94 Upper Bound",
        polymer_family="PA66",
        target_spec=[
            TargetSpecItem(property_name_std="ul94_rating", op="<=", enum_value="V-1", priority="must"),
        ],
    )
    runs_le = [
        RunSummary(
            run_id="r1",
            run_code="Run-01",
            overall_status="completed",
            properties=[RunPropertySummary(prop_id="p1", property_name_std="ul94_rating", enum_value_std="5VA")],
        ),
        RunSummary(
            run_id="r2",
            run_code="Run-02",
            overall_status="completed",
            properties=[RunPropertySummary(prop_id="p2", property_name_std="ul94_rating", enum_value_std="V-2")],
        ),
    ]
    snap_le = compute_project_analysis(project_le, runs_le, project_id="p", scope_tag="project:ul94_le_test")
    gap_le = snap_le.target_gaps[0]
    assert gap_le.met is True
    assert gap_le.best_run_code == "Run-02"
    assert gap_le.best_value_display == "V-2"

    # Strict < V-0 should pick compliant V-1.
    project_lt = ProjectSpecInput(
        project_code="ul94_lt_test",
        title="UL94 Strict Lower",
        polymer_family="PA66",
        target_spec=[
            TargetSpecItem(property_name_std="ul94_rating", op="<", enum_value="V-0", priority="must"),
        ],
    )
    runs_lt = [
        RunSummary(
            run_id="r1",
            run_code="Run-01",
            overall_status="completed",
            properties=[RunPropertySummary(prop_id="p1", property_name_std="ul94_rating", enum_value_std="V-0")],
        ),
        RunSummary(
            run_id="r2",
            run_code="Run-02",
            overall_status="completed",
            properties=[RunPropertySummary(prop_id="p2", property_name_std="ul94_rating", enum_value_std="V-1")],
        ),
    ]
    snap_lt = compute_project_analysis(project_lt, runs_lt, project_id="p", scope_tag="project:ul94_lt_test")
    assert snap_lt.target_gaps[0].met is True
    assert snap_lt.target_gaps[0].best_run_code == "Run-02"
    assert snap_lt.target_gaps[0].best_value_display == "V-1"


def test_condition_state_mismatch_never_falls_back_to_dry() -> None:
    project = ProjectSpecInput(
        project_code="cond_mismatch",
        title="Conditioned Impact Test",
        polymer_family="PA66",
        target_spec=[
            TargetSpecItem(
                property_name_std="notched_impact_kj_m2",
                op=">=",
                target_value=10.0,
                unit="kJ/m2",
                condition_state="conditioned",
                priority="must",
            ),
        ],
    )
    runs = [
        RunSummary(
            run_id="r1",
            run_code="Run-01",
            overall_status="completed",
            properties=[
                RunPropertySummary(
                    prop_id="p1",
                    property_name_std="notched_impact_kj_m2",
                    si_lower=15.0,
                    si_upper=15.0,
                    si_unit="kJ/m2",
                    condition_state="dry",
                )
            ],
        )
    ]
    snapshot = compute_project_analysis(project, runs, project_id="p", scope_tag="project:cond_mismatch")
    gap = snapshot.target_gaps[0]
    assert gap.met is False
    assert gap.condition_mismatch is True
    assert "condition_state_mismatch" in gap.status_note
    assert "conditioned" in gap.status_note
    assert "dry" in gap.status_note
    assert snapshot.joint_feasible is False


def test_failed_only_run_never_marks_target_met() -> None:
    project = ProjectSpecInput(
        project_code="failed_only",
        title="Failed Only Test",
        polymer_family="PA66",
        target_spec=[
            TargetSpecItem(property_name_std="ul94_rating", op="==", enum_value="V-0", priority="must"),
            TargetSpecItem(property_name_std="tensile_strength", op=">=", target_value=120.0, unit="MPa", priority="must"),
        ],
    )
    runs = [
        RunSummary(
            run_id="r1",
            run_code="Run-01",
            overall_status="failed",
            properties=[
                RunPropertySummary(prop_id="p1", property_name_std="ul94_rating", enum_value_std="V-0"),
                RunPropertySummary(prop_id="p2", property_name_std="tensile_strength", si_lower=150.0, si_upper=150.0, si_unit="MPa"),
            ],
        ),
        RunSummary(
            run_id="r2",
            run_code="Run-02",
            overall_status="completed",
            properties=[],
        ),
    ]
    snapshot = compute_project_analysis(project, runs, project_id="p", scope_tag="project:failed_only")
    for gap in snapshot.target_gaps:
        assert gap.met is False
        assert gap.best_run_code == "Run-01"
        assert gap.best_value_display is not None
        assert gap.status_note == "achieved_only_in_failed_run"
    assert snapshot.joint_feasible is False
    assert snapshot.joint_must_met_count == 0


def test_mixed_formulation_units_fail_validation_and_diff_warns() -> None:
    wb = ExperimentWorkbook(
        project=ProjectSpecInput(
            project_code="mixed_units",
            title="Mixed Units Check",
            polymer_family="PA66",
        ),
        runs=[
            ExperimentRunInput(
                run_code="R01",
                formulation=[
                    FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=70.0, amount_unit="wt%"),
                    FormulationComponentInput(component_role="flame_retardant", material_name="ADP", amount_value=15.0, amount_unit="phr"),
                ],
            )
        ],
    )
    report = validate_workbook(wb)
    assert report.valid is False
    assert any(
        i.severity == "error"
        and i.run_code == "R01"
        and i.field == "formulation"
        and "mixed formulation units" in i.message
        for i in report.issues
    )

    # Lineage diff between phr parent and wt% child warns instead of dumping misleading deltas.
    snap = compute_project_analysis(
        ProjectSpecInput(project_code="unit_diff", title="Unit Diff", polymer_family="PA66"),
        [
            RunSummary(
                run_id="r1",
                run_code="Run-01",
                overall_status="completed",
                formulation=[
                    FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=100.0, amount_unit="phr"),
                    FormulationComponentInput(component_role="flame_retardant", material_name="ADP", amount_value=20.0, amount_unit="phr"),
                ],
            ),
            RunSummary(
                run_id="r2",
                run_code="Run-02",
                parent_run_code="Run-01",
                overall_status="completed",
                formulation=[
                    FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=83.3, amount_unit="wt%"),
                    FormulationComponentInput(component_role="flame_retardant", material_name="ADP", amount_value=16.7, amount_unit="wt%"),
                ],
            ),
        ],
        project_id="p",
        scope_tag="project:unit_diff",
    )
    changes = snap.lineage_deltas[0].formulation_changes
    assert len(changes) == 1
    assert "unit_system_changed: phr -> wt%" in changes[0]
    assert "direct delta not comparable" in changes[0]


def test_load_project_snapshot_filters_conflict_group_id_null() -> None:
    executed_sqls: list[str] = []

    class _RecordingCursor:
        def __init__(self) -> None:
            self._sql = ""

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, sql: str, _params: Any = None) -> None:
            self._sql = sql
            executed_sqls.append(sql)

        def fetchall(self) -> list[dict[str, Any]]:
            if "FROM research_projects" in self._sql:
                return [
                    {
                        "project_id": "prj_1",
                        "project_code": "demo_proj",
                        "scope_tag": "project:demo_proj",
                        "title": "Demo",
                        "polymer_family": "PA66",
                        "status": "active",
                        "target_spec_json": [],
                        "constraints_json": {},
                        "notes": None,
                    }
                ]
            if "FROM experiment_runs" in self._sql:
                return [
                    {
                        "run_id": "run_1",
                        "run_code": "Run-01",
                        "parent_run_id": None,
                        "doc_id": "doc_1",
                        "run_date": None,
                        "operator": None,
                        "hypothesis_text": None,
                        "overall_status": "completed",
                        "changed_variables_json": [],
                    }
                ]
            return []

    class _RecordingConn:
        def cursor(self, **_kwargs: Any) -> _RecordingCursor:
            return _RecordingCursor()

    snap = load_project_snapshot(_RecordingConn(), "demo_proj", caller_scope_filter="project:demo_proj")
    assert snap is not None
    mp_sql = next(s for s in executed_sqls if "FROM material_properties" in s)
    assert "mp.conflict_group_id IS NULL" in mp_sql


def test_structured_redline_guardrail_on_demo_and_chinese_and_product_code() -> None:
    snapshot = compute_project_analysis(
        _pa66_fr_demo_project(),
        _pa66_fr_demo_runs(),
        project_id="prj_demo",
        scope_tag="project:pa66_fr_demo",
    )

    # Even when text casually says "避免 Run-02" elsewhere, ADP 16 / 16.0 / 17 wt% MUST fire!
    for candidate in ("ADP 16 wt%", "ADP 16.0 wt%", "ADP 17 wt%"):
        proposal = (
            "## 2. 课题历史变量规律与避坑红线\n"
            "- 避免 Run-02 的脆断问题。\n\n"
            "## 3. 下一轮对照实验建议方案\n"
            f"### 方案 1\n- PA66 53.5 wt% + GF 30 wt% + {candidate} + Irganox 1098 0.5 wt%\n"
        )
        warnings = audit_proposal_guardrails(proposal, snapshot)
        overlap = [w for w in warnings if w.code == "redline_overlap_warning"]
        assert overlap, f"Expected redline_overlap_warning for {candidate}"
        assert "Irganox 1098" not in overlap[0].message
        assert "Glass Fiber" not in overlap[0].message

    # Safe ADP 15 wt% (below 16 - 0.5 = 15.5) must NOT trigger overlap!
    safe_proposal = (
        "## 2. 课题历史变量规律与避坑红线\n"
        "- 避免 Run-02 的脆断红线（ADP 16 wt%）。\n\n"
        "### 方案 1\n"
        "- PA66 49.5 wt% + GF 30 wt% + ADP 15 wt% + POE-g-MAH 5 wt% + Irganox 1098 0.5 wt%\n"
    )
    assert [w for w in audit_proposal_guardrails(safe_proposal, snapshot) if w.code == "redline_overlap_warning"] == []

    # Chinese material name + digit product code blocker extraction.
    custom_snap = compute_project_analysis(
        ProjectSpecInput(project_code="zh_blocker", title="ZH Blocker", polymer_family="PA66"),
        [
            RunSummary(
                run_id="r1",
                run_code="Run-01",
                overall_status="partial",
                formulation=[
                    FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=87.5, amount_unit="wt%"),
                    FormulationComponentInput(component_role="flame_retardant", material_name="二乙基次膦酸铝 (ADP)", amount_value=12.0, amount_unit="wt%"),
                    FormulationComponentInput(component_role="antioxidant", material_name="Irganox 1098", amount_value=0.5, amount_unit="wt%"),
                ],
            ),
            RunSummary(
                run_id="r2",
                run_code="Run-02",
                overall_status="failed",
                formulation=[
                    FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=81.0, amount_unit="wt%"),
                    FormulationComponentInput(component_role="flame_retardant", material_name="二乙基次膦酸铝 (ADP)", amount_value=17.0, amount_unit="wt%"),
                    FormulationComponentInput(component_role="antioxidant", material_name="Irganox 1098", amount_value=2.0, amount_unit="wt%"),
                ],
                outcomes=[OutcomeNoteInput(outcome_type="failure_mode", severity="blocker", summary_text="Blooming & brittleness")],
            ),
        ],
        project_id="p",
        scope_tag="project:zh_blocker",
    )
    zh_proposal = (
        "### 方案 1\n"
        "- PA66 80.5 wt% + 二乙基次膦酸铝 17.5 wt% + Irganox 1098 2.0 wt%\n"
        "- 避免 Run-01 以外的无效对比。\n"
    )
    zh_warnings = [w for w in audit_proposal_guardrails(zh_proposal, custom_snap) if w.code == "redline_overlap_warning"]
    assert len(zh_warnings) == 2
    combined_msg = " | ".join(w.message for w in zh_warnings)
    assert "二乙基次膦酸铝" in combined_msg
    assert "Irganox 1098" in combined_msg


def test_mass_balance_arrow_line_and_phr_matrix_and_blank_reset() -> None:
    snapshot = compute_project_analysis(
        _pa66_fr_demo_project(),
        _pa66_fr_demo_runs(),
        project_id="prj_demo",
        scope_tag="project:pa66_fr_demo",
    )

    # Proposal line with arrow "Run-03 → PA66 60 wt% + GF 30 wt% + ADP 20 wt%" sums to 110 wt%!
    arrow_proposal = (
        "### 方案 1\n"
        "- Run-03 → PA66 60 wt% + GF 30 wt% + ADP 20 wt%\n"
        "- 避免 Run-02。\n"
    )
    arrow_warnings = audit_proposal_guardrails(arrow_proposal, snapshot)
    assert any(w.code == "formulation_wt_sum_violation" and "110" in w.message for w in arrow_warnings)

    # Pure delta line "ADP: 12 -> 16 wt%" must NOT trigger wt_sum violation.
    delta_only = (
        "### 方案 1\n"
        "- ADP: 12 -> 14 wt%\n"
        "- 避免 Run-02。\n"
    )
    assert not any(w.code == "formulation_wt_sum_violation" for w in audit_proposal_guardrails(delta_only, snapshot))

    # phr matrix != 100 triggers formulation_phr_matrix_violation.
    phr_bad = (
        "### 方案 1\n"
        "- Epoxy 80 phr + DDM 27 phr\n"
        "- 避免 Run-02。\n"
    )
    phr_warnings = audit_proposal_guardrails(phr_bad, snapshot)
    assert any(w.code == "formulation_phr_matrix_violation" and "80" in w.message for w in phr_warnings)

    # Valid phr matrix == 100 passes.
    phr_good = (
        "### 方案 1\n"
        "- Epoxy 100 phr + DDM 27 phr\n"
        "- 避免 Run-02。\n"
    )
    assert not any(w.code == "formulation_phr_matrix_violation" for w in audit_proposal_guardrails(phr_good, snapshot))

    # Common resin token ABS supported, and blank lines without headings reset accumulator.
    unheaded_separate = (
        "- ABS 60 wt%\n\n"
        "- GF 30 wt%\n\n"
        "- 避免 Run-02。\n"
    )
    assert not any(w.code == "formulation_wt_sum_violation" for w in audit_proposal_guardrails(unheaded_separate, snapshot))


def test_temp_guardrail_plain_c_kelvin_and_tight_window() -> None:
    snapshot = compute_project_analysis(
        _pa66_fr_demo_project(),  # max_melt_temp_c = 300
        _pa66_fr_demo_runs(),
        project_id="prj_demo",
        scope_tag="project:pa66_fr_demo",
    )
    proposal = (
        "### 方案 1\n"
        "- 避免 Run-02 历史失败，建议加工温度升至 305 C 以提升流动性。\n"
        "- 另设对照在 585 K 下挤出测试。\n"
        "- 安全上限不超过 300 C。\n"
    )
    warnings = [w for w in audit_proposal_guardrails(proposal, snapshot) if w.code == "constraint_temp_exceeded"]
    msgs = " | ".join(w.message for w in warnings)
    assert "305 °C" in msgs
    assert "585 K" in msgs
    assert "300 °C exceeds" not in msgs

    # Historical failure mentioned earlier on the same line must NOT suppress 310 °C.
    tight_window = (
        "### 方案 1\n"
        "- 针对 Run-02 历史失败问题，改用 310 °C 注塑。\n"
    )
    tw_warnings = [w for w in audit_proposal_guardrails(tight_window, snapshot) if w.code == "constraint_temp_exceeded"]
    assert any("310 °C" in w.message for w in tw_warnings)


def test_fabricated_predictions_extended_phrasings_without_false_positives() -> None:
    snapshot = compute_project_analysis(
        _pa66_fr_demo_project(),
        _pa66_fr_demo_runs(),
        project_id="prj_demo",
        scope_tag="project:pa66_fr_demo",
    )
    bad = (
        "### 方案 1\n"
        "- 避免 Run-02。\n"
        "- 拉伸强度可达 145 MPa。\n"
        "- 将达到约 142 MPa。\n"
        "- It will hit 142 MPa in the next trial.\n"
        "- expected tensile strength: 145 MPa.\n"
    )
    fab_warnings = [w for w in audit_proposal_guardrails(bad, snapshot) if w.code == "fabricated_exact_prediction_warning"]
    assert len(fab_warnings) >= 4

    clean = (
        "### 方案 1\n"
        "- 避免 Run-02。\n"
        "- 参考 [Run-03] 实测 133 MPa，目标 >= 135 MPa。\n"
        "- 预计拉伸强度可达 136~142 MPa 区间。\n"
    )
    clean_fab = [w for w in audit_proposal_guardrails(clean, snapshot) if w.code == "fabricated_exact_prediction_warning"]
    assert clean_fab == []


def test_wt_sum_valid_leading_loading_and_inline_transitions() -> None:
    snapshot = compute_project_analysis(
        _pa66_fr_demo_project(),
        _pa66_fr_demo_runs(),
        project_id="prj_demo",
        scope_tag="project:pa66_fr_demo",
    )

    # Valid 100 wt% recipe with "+ 16 wt% ADP" (leading number before component name)
    leading_loading = (
        "### 方案 1\n"
        "- PA66 53.5 wt% + GF 30 wt% + 16 wt% ADP + AO 0.5 wt%\n"
        "- 避免 Run-02。\n"
    )
    assert not any(
        w.code == "formulation_wt_sum_violation"
        for w in audit_proposal_guardrails(leading_loading, snapshot)
    )

    # Valid inline transition summing targets: 53.5 + 30 + 16 + 0.5 = 100 wt%
    inline_transition = (
        "### 方案 1\n"
        "- PA66 57.5 -> 53.5 wt% + GF 30 wt% + ADP 12 -> 16 wt% + AO 0.5 wt%\n"
        "- 避免 Run-02。\n"
    )
    assert not any(
        w.code == "formulation_wt_sum_violation"
        for w in audit_proposal_guardrails(inline_transition, snapshot)
    )

    # Invalid inline transition summing targets: 60 + 30 + 20 = 110 wt% -> MUST still catch!
    bad_transition = (
        "### 方案 1\n"
        "- PA66 57.5 -> 60 wt% + GF 30 wt% + ADP 12 -> 20 wt%\n"
        "- 避免 Run-02。\n"
    )
    assert any(
        w.code == "formulation_wt_sum_violation" and "110" in w.message
        for w in audit_proposal_guardrails(bad_transition, snapshot)
    )


def test_temp_guardrail_not_exceed_and_redline_inverted_table_negation_and_dims() -> None:
    snapshot = compute_project_analysis(
        _pa66_fr_demo_project(),  # max_melt_temp_c = 300
        _pa66_fr_demo_runs(),
        project_id="prj_demo",
        scope_tag="project:pa66_fr_demo",
    )

    # "do not exceed 310 C" and "not exceed 310 C" must NOT trigger constraint_temp_exceeded.
    limit_text = (
        "### 方案 1\n"
        "- Barrel temp must do not exceed 310 C; nozzle should not exceed 315 C.\n"
        "- 避免 Run-02。\n"
    )
    assert not any(
        w.code == "constraint_temp_exceeded"
        for w in audit_proposal_guardrails(limit_text, snapshot)
    )

    # Earlier sentence limit must NOT suppress a later recommendation.
    split_clause = (
        "### 方案 1\n"
        "- Do not exceed 300 C, instead try 310 C.\n"
    )
    assert any(
        w.code == "constraint_temp_exceeded" and "310 °C" in w.message
        for w in audit_proposal_guardrails(split_clause, snapshot)
    )

    # Inverted "16 wt% ADP", parenthesized "ADP (16 wt%)", and table "| ADP | 16 wt% |" catch overlap.
    for snippet in (
        "- PA66 53.5 wt% + GF 30 wt% + 16 wt% ADP + AO 0.5 wt%",
        "- PA66 53.5 wt% + GF 30 wt% + ADP (16 wt%) + AO 0.5 wt%",
        "| ADP | 16 wt% |",
    ):
        proposal = f"### 方案 1\n{snippet}\n- 避免 Run-02。\n"
        assert any(
            w.code == "redline_overlap_warning"
            for w in audit_proposal_guardrails(proposal, snapshot)
        ), f"Expected redline_overlap_warning for: {snippet}"

    # "不要使用 ADP 16 wt%" is locally negated -> no overlap warning.
    negated = (
        "### 方案 1\n"
        "- 不要使用 ADP 16 wt%（Run-02 红线）。\n"
    )
    assert not any(
        w.code == "redline_overlap_warning"
        for w in audit_proposal_guardrails(negated, snapshot)
    )

    # Pure dimension parenthetical "4.5 mm" is NOT emitted as a material alias.
    gf_aliases = _derive_material_aliases("Chopped E-Glass Fiber (4.5 mm)")
    assert "4.5 mm" not in gf_aliases

    # Loading exactly matching a non-failed run is NOT flagged even if within 0.5 wt% of blocker.
    close_snap = compute_project_analysis(
        ProjectSpecInput(project_code="close_safe", title="Close Safe", polymer_family="PA66"),
        [
            RunSummary(
                run_id="r1",
                run_code="Run-01",
                overall_status="partial",
                formulation=[
                    FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=85.0, amount_unit="wt%"),
                    FormulationComponentInput(component_role="flame_retardant", material_name="Aluminum Diethylphosphinate (ADP)", amount_value=15.0, amount_unit="wt%"),
                ],
            ),
            RunSummary(
                run_id="r2",
                run_code="Run-02",
                overall_status="failed",
                formulation=[
                    FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=84.6, amount_unit="wt%"),
                    FormulationComponentInput(component_role="flame_retardant", material_name="Aluminum Diethylphosphinate (ADP)", amount_value=15.4, amount_unit="wt%"),
                ],
                outcomes=[OutcomeNoteInput(outcome_type="failure_mode", severity="blocker", summary_text="Brittle at 15.4 wt%")],
            ),
        ],
        project_id="p",
        scope_tag="project:close_safe",
    )
    safe_15 = (
        "### 方案 1\n"
        "- PA66 85.0 wt% + ADP 15.0 wt%\n"
        "- 避免 Run-02。\n"
    )
    assert not any(
        w.code == "redline_overlap_warning"
        for w in audit_proposal_guardrails(safe_15, close_snap)
    )
