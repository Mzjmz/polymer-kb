"""Offline unit tests for Wave 6 Track 3: analytics.py and advisor.py."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.experiments.advisor import (
    advise_next_experiment,
    audit_proposal_guardrails,
    build_external_literature_query,
    dashscope_experiment_advisor,
    render_deterministic_snapshot_brief,
)
from polymer_kb.experiments.analytics import (
    compute_project_analysis,
    list_projects_in_scope,
    load_project_snapshot,
)
from polymer_kb.experiments.models import (
    ExternalLiteratureRef,
    FormulationComponentInput,
    OutcomeNoteInput,
    ProcessParamInput,
    ProjectSpecInput,
    RunPropertySummary,
    RunSummary,
    TargetSpecItem,
)


def _pa66_project() -> ProjectSpecInput:
    return ProjectSpecInput(
        project_code="pa66_fr_2026",
        title="PA66 GF30 Halogen-Free Flame Retardant",
        polymer_family="PA66",
        status="active",
        target_spec=[
            TargetSpecItem(
                property_name_std="ul94_rating",
                op="==",
                enum_value="V-0",
                priority="must",
            ),
            TargetSpecItem(
                property_name_std="notched_impact_kj_m2",
                op=">=",
                target_value=14.0,
                unit="kJ/m2",
                condition_state="dry",
                priority="must",
            ),
            TargetSpecItem(
                property_name_std="tensile_strength",
                op=">=",
                target_value=120.0,
                unit="MPa",
                condition_state="dry",
                priority="should",
            ),
            TargetSpecItem(
                property_name_std="water_absorption_24h",
                op="<=",
                target_value=1.2,
                unit="%",
                priority="nice",
            ),
        ],
        constraints={"max_melt_temp_c": 280},
    )


def _pa66_runs() -> list[RunSummary]:
    return [
        RunSummary(
            run_id="run_01",
            run_code="Run-01",
            parent_run_code=None,
            run_date="2026-01-10",
            overall_status="completed",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=58.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="flame_retardant", material_name="ADP", amount_value=12.0, amount_unit="wt%"),
            ],
            process_params=[
                ProcessParamInput(stage="compounding", param_name_std="barrel_temp_c", raw_value_str="260 °C", si_value=260.0, si_unit="°C"),
                ProcessParamInput(stage="compounding", param_name_std="screw_rpm", raw_value_str="250 rpm", si_value=250.0, si_unit="rpm"),
            ],
            properties=[
                RunPropertySummary(prop_id="p1", property_name_std="ul94_rating", enum_value_std="V-1"),
                RunPropertySummary(prop_id="p2", property_name_std="notched_impact_kj_m2", si_lower=11.2, si_upper=11.2, si_unit="kJ/m2", condition_state="dry"),
                RunPropertySummary(prop_id="p3", property_name_std="tensile_strength", si_lower=126.0, si_upper=126.0, si_unit="MPa", condition_state="dry"),
                RunPropertySummary(prop_id="p4", property_name_std="water_absorption_24h", si_lower=1.4, si_upper=1.4, si_unit="%"),
            ],
            outcomes=[
                OutcomeNoteInput(outcome_type="observation", severity="info", summary_text="Good processing stability; V-1 dripping borderline."),
            ],
        ),
        RunSummary(
            run_id="run_02",
            run_code="Run-02",
            parent_run_code="Run-01",
            run_date="2026-01-12",
            overall_status="partial",
            changed_variables=["ADP 12 -> 14 wt%"],
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=56.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="flame_retardant", material_name="ADP", amount_value=14.0, amount_unit="wt%"),
            ],
            process_params=[
                ProcessParamInput(stage="compounding", param_name_std="barrel_temp_c", raw_value_str="265 °C", si_value=265.0, si_unit="°C"),
                ProcessParamInput(stage="compounding", param_name_std="screw_rpm", raw_value_str="250 rpm", si_value=250.0, si_unit="rpm"),
            ],
            properties=[
                RunPropertySummary(prop_id="p5", property_name_std="ul94_rating", enum_value_std="V-1"),
                RunPropertySummary(prop_id="p6", property_name_std="notched_impact_kj_m2", si_lower=9.2, si_upper=9.2, si_unit="kJ/m2", condition_state="dry"),
                RunPropertySummary(prop_id="p7", property_name_std="tensile_strength", si_lower=121.0, si_upper=121.0, si_unit="MPa", condition_state="dry"),
                RunPropertySummary(prop_id="p8", property_name_std="water_absorption_24h", si_lower=1.3, si_upper=1.3, si_unit="%"),
            ],
            outcomes=[
                OutcomeNoteInput(outcome_type="observation", severity="warning", failure_category="dispersion_poor", summary_text="Slight ADP agglomeration observed on die lip."),
            ],
        ),
        RunSummary(
            run_id="run_03",
            run_code="Run-03",
            parent_run_code="Run-02",
            run_date="2026-01-15",
            overall_status="failed",
            changed_variables=["ADP 14 -> 16 wt%"],
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=54.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="flame_retardant", material_name="ADP", amount_value=16.0, amount_unit="wt%"),
            ],
            process_params=[
                ProcessParamInput(stage="compounding", param_name_std="barrel_temp_c", raw_value_str="275 °C", si_value=275.0, si_unit="°C"),
                ProcessParamInput(stage="compounding", param_name_std="screw_rpm", raw_value_str="250 rpm", si_value=250.0, si_unit="rpm"),
            ],
            properties=[
                RunPropertySummary(prop_id="p9", property_name_std="ul94_rating", enum_value_std="V-0"),
                RunPropertySummary(prop_id="p10", property_name_std="notched_impact_kj_m2", si_lower=6.4, si_upper=6.4, si_unit="kJ/m2", condition_state="dry"),
                RunPropertySummary(prop_id="p11", property_name_std="tensile_strength", si_lower=118.0, si_upper=118.0, si_unit="MPa", condition_state="dry"),
                RunPropertySummary(prop_id="p12", property_name_std="water_absorption_24h", si_lower=1.1, si_upper=1.1, si_unit="%"),
            ],
            outcomes=[
                OutcomeNoteInput(
                    outcome_type="failure_mode",
                    severity="blocker",
                    failure_category="brittle_fracture",
                    summary_text="Severe brittle fracture during Izod test; strand snapping.",
                ),
            ],
        ),
        RunSummary(
            run_id="run_04",
            run_code="Run-04",
            parent_run_code="Run-02",
            run_date="2026-01-18",
            overall_status="partial",
            changed_variables=["Added POE-g-MAH 6 wt%", "ADP 14 -> 12 wt%"],
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=52.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="flame_retardant", material_name="ADP", amount_value=12.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="toughener", material_name="POE-g-MAH", amount_value=6.0, amount_unit="wt%"),
            ],
            process_params=[
                ProcessParamInput(stage="compounding", param_name_std="barrel_temp_c", raw_value_str="265 °C", si_value=265.0, si_unit="°C"),
                ProcessParamInput(stage="compounding", param_name_std="screw_rpm", raw_value_str="300 rpm", si_value=300.0, si_unit="rpm"),
            ],
            properties=[
                RunPropertySummary(prop_id="p13", property_name_std="ul94_rating", enum_value_std="V-0"),
                RunPropertySummary(prop_id="p14", property_name_std="notched_impact_kj_m2", si_lower=11.8, si_upper=11.8, si_unit="kJ/m2", condition_state="dry"),
                RunPropertySummary(prop_id="p15", property_name_std="tensile_strength", si_lower=116.0, si_upper=116.0, si_unit="MPa", condition_state="dry"),
                RunPropertySummary(prop_id="p16", property_name_std="water_absorption_24h", si_lower=1.05, si_upper=1.05, si_unit="%"),
                RunPropertySummary(prop_id="p17", property_name_std="notched_impact_kj_m2", si_lower=16.5, si_upper=16.5, si_unit="kJ/m2", condition_state="conditioned"),
            ],
            outcomes=[
                OutcomeNoteInput(outcome_type="observation", severity="info", summary_text="V-0 achieved with toughener; dry notched impact still short of 14 kJ/m2."),
            ],
        ),
        RunSummary(
            run_id="run_05",
            run_code="Run-05",
            parent_run_code="Run-04",
            run_date="2026-01-20",
            overall_status="aborted",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=50.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="flame_retardant", material_name="ADP", amount_value=12.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="toughener", material_name="POE-g-MAH", amount_value=8.0, amount_unit="wt%"),
            ],
            process_params=[
                ProcessParamInput(stage="compounding", param_name_std="barrel_temp_c", raw_value_str="270 °C", si_value=270.0, si_unit="°C"),
                ProcessParamInput(stage="compounding", param_name_std="screw_rpm", raw_value_str="300 rpm", si_value=300.0, si_unit="rpm"),
            ],
            properties=[],
            outcomes=[
                OutcomeNoteInput(outcome_type="observation", severity="info", summary_text="Torque overload during feeding; run aborted."),
            ],
        ),
    ]


class _ExplodingConn:
    """Fake DB connection that fails immediately if any query is attempted."""

    def cursor(self, **_kwargs: Any) -> Any:
        raise AssertionError("DB query must not execute when scope gate rejects caller")


def test_compute_project_analysis_gaps_deltas_and_redlines() -> None:
    snapshot = compute_project_analysis(
        _pa66_project(),
        _pa66_runs(),
        project_id="prj_test001",
        scope_tag="project:pa66_fr_2026",
    )
    assert snapshot.run_count == 5
    gap_map = {g.property_name_std: g for g in snapshot.target_gaps}

    # UL94 == V-0 prefers non-failed Run-04 over failed Run-03
    ul94 = gap_map["ul94_rating"]
    assert ul94.met is True
    assert ul94.best_run_code == "Run-04"
    assert ul94.best_value_display == "V-0"

    # Dry notched impact >= 14.0 ignores conditioned 16.5 from Run-04
    impact = gap_map["notched_impact_kj_m2"]
    assert impact.met is False
    assert impact.best_run_code == "Run-04"
    assert impact.gap_value == -2.2
    assert "shortfall: -2.2 kJ/m2" in impact.status_note

    # Tensile >= 120.0 met by Run-01 (126 MPa)
    tensile = gap_map["tensile_strength"]
    assert tensile.met is True
    assert tensile.best_run_code == "Run-01"
    assert tensile.gap_value == 6.0

    # Water absorption <= 1.2 met by Run-04 (1.05 %, skipping failed Run-03's 1.1 %)
    wa = gap_map["water_absorption_24h"]
    assert wa.met is True
    assert wa.best_run_code == "Run-04"
    assert wa.gap_value == 0.15

    # Lineage deltas
    delta_2_3 = next(d for d in snapshot.lineage_deltas if d.parent_run_code == "Run-02" and d.child_run_code == "Run-03")
    assert any("flame_retardant ADP: 14 -> 16 wt% (+2)" in s for s in delta_2_3.formulation_changes)
    assert any("compounding.barrel_temp_c: 265 -> 275 °C" in s for s in delta_2_3.process_changes)
    assert any("notched_impact_kj_m2 (dry): 9.2 -> 6.4 kJ/m2 (-2.8)" in s for s in delta_2_3.property_changes)
    assert any("ul94_rating: V-1 -> V-0" in s for s in delta_2_3.property_changes)

    delta_2_4 = next(d for d in snapshot.lineage_deltas if d.parent_run_code == "Run-02" and d.child_run_code == "Run-04")
    assert any("added toughener POE-g-MAH: 6 wt%" in s for s in delta_2_4.formulation_changes)

    # Redlines: blocker first, aborted summary included, hints populated
    assert len(snapshot.redlines) == 3
    assert snapshot.redlines[0].severity == "blocker"
    assert snapshot.redlines[0].run_code == "Run-03"
    assert "ADP 16 wt%" in snapshot.redlines[0].formulation_hint
    assert "compounding.barrel_temp_c=275 °C" in snapshot.redlines[0].process_hint
    assert all(r.severity == "warning" for r in snapshot.redlines[1:])
    assert {r.run_code for r in snapshot.redlines[1:]} == {"Run-02", "Run-05"}


def test_scope_isolation_blocks_public_and_cross_project() -> None:
    conn = _ExplodingConn()
    assert list_projects_in_scope(conn, caller_scope_filter="public") == []
    assert list_projects_in_scope(conn, caller_scope_filter="") == []
    assert load_project_snapshot(conn, "pa66_fr_2026", caller_scope_filter="public") is None
    assert load_project_snapshot(conn, "pa66_fr_2026", caller_scope_filter="project:other_proj") is None
    assert load_project_snapshot(conn, "INVALID!!CODE", caller_scope_filter="project:pa66_fr_2026") is None


def test_advise_next_experiment_abstention_fallback_and_full_mode_d() -> None:
    empty_snapshot = compute_project_analysis(
        _pa66_project(),
        [],
        project_id="prj_empty",
        scope_tag="project:pa66_fr_2026",
    )
    abstained = advise_next_experiment(empty_snapshot, "如何提升缺口冲击？")
    assert abstained.mode == "D"
    assert abstained.abstained is True
    assert abstained.abstention_reason == "no_experiment_runs"

    snapshot = compute_project_analysis(
        _pa66_project(),
        _pa66_runs(),
        project_id="prj_test001",
        scope_tag="project:pa66_fr_2026",
    )
    refs = [
        ExternalLiteratureRef(
            doc_id="doc_lit_001",
            block_id="blk_012",
            page_no=4,
            file_name="pa66_fr_review.pdf",
            excerpt="Core-shell toughener with compatibilizer improves dry impact without losing UL94 V-0.",
        )
    ]

    # Zero-LLM fallback
    fallback = advise_next_experiment(
        snapshot,
        "如何提升干态缺口冲击至 14 kJ/m2 以上？",
        literature_search_fn=lambda _q: refs,
        synthesize_fn=None,
    )
    assert fallback.abstained is False
    assert fallback.mode == "D"
    assert "notched_impact_kj_m2" in fallback.proposal_text
    assert "[Run-03]" in fallback.proposal_text
    assert "[外部文献|doc_lit_001|blk_012|p.4]" in fallback.proposal_text
    assert not any(w.severity == "blocker" for w in fallback.guardrail_warnings)

    # Full Mode D call verifying prompt context carries gaps, deltas, redlines, and literature
    captured: dict[str, str] = {}

    def _mock_synth(system_prompt: str, user_prompt: str) -> str:
        captured["system"] = system_prompt
        captured["user"] = user_prompt
        return (
            "## 1. 当前课题进度与目标差距\n"
            "- [Run-04] 实测 11.8 kJ/m2，目标 >= 14 kJ/m2。\n\n"
            "## 2. 课题历史变量规律与避坑红线\n"
            "- 避免 [Run-03] 的脆断红线（ADP 16 wt%）。\n\n"
            "## 3. 下一轮对照实验建议方案（2~4 组）\n"
            "### 方案 1\n"
            "- PA66 53 wt% + GF30 30 wt% + ADP 11 wt% + POE-g-MAH 6 wt%（[课题内推] [外部文献|doc_lit_001|blk_012|p.4]），加工温度 265 °C。\n\n"
            "## 4. 优先验证测试项与风险提示\n"
            "- 优先复测干态缺口冲击与 UL94。\n"
        )

    lit_query = build_external_literature_query(snapshot, "增韧协同阻燃")
    assert "PA66" in lit_query
    assert "notched impact" in lit_query
    assert "缺口冲击" in lit_query

    result = advise_next_experiment(
        snapshot,
        "增韧协同阻燃",
        literature_search_fn=lambda _q: refs,
        synthesize_fn=_mock_synth,
    )
    assert result.mode == "D"
    assert result.abstained is False
    assert result.guardrail_warnings == []
    assert "[Run-02 -> Run-03]" in captured["user"]
    assert "brittle_fracture" in captured["user"]
    assert "doc_lit_001" in captured["user"]
    assert "不得更改" in captured["system"]

    # Deterministic brief helper check
    brief = render_deterministic_snapshot_brief(snapshot, refs)
    assert "## 1. 当前课题进度与目标差距" in brief
    assert "## 3. 外部公开文献参考" in brief


def test_audit_proposal_guardrails_catches_all_hazards() -> None:
    snapshot = compute_project_analysis(
        _pa66_project(),
        _pa66_runs(),
        project_id="prj_test001",
        scope_tag="project:pa66_fr_2026",
    )

    bad_proposal = (
        "### 方案 1\n"
        "- PA66 56 wt% + GF30 30 wt% + ADP 12 wt% + POE-g-MAH 8 wt%\n"
        "- 建议将熔体温度提高至 305 °C 以改善分散。\n"
        "- 预计拉伸强度将精确达到 142.5 MPa。\n"
        "- 方案 2 尝试复现 ADP 16 wt% 进行对比。\n"
    )
    warnings = audit_proposal_guardrails(bad_proposal, snapshot)
    codes = {w.code: w.severity for w in warnings}
    assert codes["formulation_wt_sum_violation"] == "blocker"
    assert codes["constraint_temp_exceeded"] == "blocker"
    assert codes["fabricated_exact_prediction_warning"] == "warning"
    assert codes["redline_overlap_warning"] == "warning"
    overlap_msg = next(w.message for w in warnings if w.code == "redline_overlap_warning")
    assert "ADP 16 wt%" in overlap_msg
    assert "GF30 30 wt%" not in overlap_msg

    clean_proposal = (
        "### 方案 1\n"
        "- PA66 53 wt% + GF30 30 wt% + ADP 11 wt% + POE-g-MAH 6 wt%\n"
        "- 参考 Run-03 实测 118 MPa，目标 >= 14 kJ/m²。\n"
        "- 熔体温度不得超过 280 °C，建议维持 265 °C；避免 Run-03 的红线组合。\n"
    )
    clean_warnings = audit_proposal_guardrails(clean_proposal, snapshot)
    assert clean_warnings == []


def test_dashscope_experiment_advisor_caches_at_temp_zero(tmp_path: Path) -> None:
    call_count = 0
    seen_payloads: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        seen_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "## 1. 当前课题进度与目标差距\n- ok",
                        }
                    }
                ],
                "usage": {"total_tokens": 42},
            },
        )

    transport = httpx.MockTransport(_handler)
    with DashScopeClient(
        tmp_path / "cache",
        api_key="test-key",
        transport=transport,
    ) as client:
        synth = dashscope_experiment_advisor(
            client,
            model_id="qwen-plus",
            prompt_version="exp-advisor-v1",
        )
        out1 = synth("sys prompt", "user prompt")
        out2 = synth("sys prompt", "user prompt")

    assert out1 == out2
    assert call_count == 1
    assert seen_payloads[0]["temperature"] == 0
    assert seen_payloads[0]["model"] == "qwen-plus"
    assert seen_payloads[0]["max_tokens"] == 2048

    cached_files = list((tmp_path / "cache" / "extraction").rglob("*.json"))
    assert len(cached_files) == 1
    record = json.loads(cached_files[0].read_text(encoding="utf-8"))
    assert record["prompt_version"] == "exp-advisor-v1"
    assert record["schema_version"] == "exp-advisor-v1"
    assert record["temperature"] == 0
