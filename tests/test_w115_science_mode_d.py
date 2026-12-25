"""Wave 11.5 Slice 2 regression tests: Mode D gating, guardrails, DoE, Router, PG-Gate & Linter."""

from __future__ import annotations

import json
import math
import threading
from collections.abc import Callable
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from polymer_kb.api.app import create_app
from polymer_kb.experiments.advisor import (
    advise_next_experiment,
    audit_proposal_guardrails,
)
from polymer_kb.experiments.analytics import compute_project_analysis
from polymer_kb.experiments.doe import (
    _prop_cond_bucket,
    _select_condition_matched_props,
    generate_doe_recommendation,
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
from polymer_kb.query.answerer import lint_draft_against_passages
from polymer_kb.query.models import (
    CellCitation,
    ConditionEcho,
    GatedPropertyFact,
    MultiPropertyFilterQuery,
    PropertyPredicate,
)
from polymer_kb.query.pg_gate import _compute_pareto_grade_ids, _pareto_condition_key
from polymer_kb.query.router import StructuredParseError, parse_structured_query, route_query


def _make_pa66_project() -> ProjectSpecInput:
    return ProjectSpecInput(
        project_code="w115_pa66_fr",
        title="PA66 Flame Retardant W115",
        polymer_family="PA66",
        status="active",
        target_spec=[
            TargetSpecItem(
                property_name_std="tensile_strength",
                op=">=",
                target_value=150.0,
                unit="MPa",
                condition_state="dry",
                priority="must",
            ),
            TargetSpecItem(
                property_name_std="ul94_rating",
                op=">=",
                enum_value="V-0",
                condition_state="dry",
                priority="must",
            ),
        ],
        constraints={"max_melt_temp_c": 295.0},
    )


def _make_runs(n: int = 3) -> list[RunSummary]:
    runs: list[RunSummary] = []
    ul94_cycle = ["V-2", "V-1", "V-0", "V-0", "5VB", "V-1", "V-2", "V-0", "V-0"]
    for i in range(1, n + 1):
        adp = 8.0 + 1.5 * i
        poe = 2.0 + 0.5 * (i % 4)
        gf = 30.0
        pa = round(100.0 - gf - adp - poe, 2)
        melt_t = 275.0 + 2.0 * (i % 6)
        runs.append(
            RunSummary(
                run_id=f"r{i}",
                run_code=f"Run-{i:02d}",
                run_date=f"2026-01-{i:02d}",
                overall_status="failed" if i == 2 else "completed",
                formulation=[
                    FormulationComponentInput(
                        material_name="PA66",
                        component_role="matrix",
                        amount_value=pa,
                        amount_unit="wt%",
                    ),
                    FormulationComponentInput(
                        material_name="GF30",
                        component_role="filler",
                        amount_value=gf,
                        amount_unit="wt%",
                    ),
                    FormulationComponentInput(
                        material_name="ADP",
                        component_role="flame_retardant",
                        amount_value=adp,
                        amount_unit="wt%",
                    ),
                    FormulationComponentInput(
                        material_name="POE-g-MAH",
                        component_role="toughener",
                        amount_value=poe,
                        amount_unit="wt%",
                    ),
                ],
                process_params=[
                    ProcessParamInput(
                        stage="compounding",
                        param_name_std="melt_temp",
                        raw_value_str=f"{melt_t:g} C",
                        si_value=melt_t,
                        si_unit="°C",
                    ),
                ],
                properties=[
                    RunPropertySummary(
                        prop_id=f"pts_{i}",
                        property_name_std="tensile_strength",
                        si_lower=135.0 + 3.0 * i,
                        si_upper=135.0 + 3.0 * i,
                        si_unit="MPa",
                        condition_state="dry",
                    ),
                    RunPropertySummary(
                        prop_id=f"pul_{i}",
                        property_name_std="ul94_rating",
                        enum_value_std=ul94_cycle[(i - 1) % len(ul94_cycle)],
                        condition_state="dry",
                    ),
                ],
                outcomes=(
                    [
                        OutcomeNoteInput(
                            outcome_type="failure_mode",
                            severity="blocker",
                            failure_category="blooming",
                            summary_text="Surface blooming observed at elevated ADP loading.",
                        )
                    ]
                    if i == 2
                    else []
                ),
            )
        )
    return runs


def _parse_sse_events(raw_text: str) -> list[tuple[str, dict[str, object]]]:
    events: list[tuple[str, dict[str, object]]] = []
    for block in raw_text.split("\n\n"):
        name = ""
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                name = line.partition(":")[2].strip()
            elif line.startswith("data:"):
                data_lines.append(line.partition(":")[2].strip())
        if name and data_lines:
            events.append((name, json.loads("\n".join(data_lines))))
    return events


def test_mode_d_pass1_strictly_gated_no_unverified_token_leak() -> None:
    snap = compute_project_analysis(
        _make_pa66_project(),
        _make_runs(3),
        project_id="p_w115",
        scope_tag="project:w115_pa66_fr",
    )
    cancel_evt = threading.Event()
    tokens: list[str] = []
    saw_pass1_token_cb: list[bool] = []
    saw_cancel_evt: list[bool] = []
    call_count = 0

    def _synth_repair(
        _sys: str,
        _prompt: str,
        *,
        on_token: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> str:
        nonlocal call_count
        call_count += 1
        saw_pass1_token_cb.append(on_token is not None)
        saw_cancel_evt.append(cancel_event is cancel_evt)
        if call_count == 1:
            bad = "### 方案 1\n- PA66 55 wt% + GF30 30 wt% + ADP 25 wt%\n- 熔体温度 320 °C\n"
            if on_token is not None:
                on_token(bad)
            return bad
        return (
            "## 3. 下一轮对照实验建议方案\n"
            "### 方案 1\n"
            "- PA66 55 wt% + GF30 30 wt% + ADP 10 wt% + POE-g-MAH 5 wt% [课题内推]\n"
            "- 熔体温度 285 °C，避免采用 Run-02 红线高添加量。\n"
        )

    res = advise_next_experiment(
        snap,
        "下一轮实验方案",
        synthesize_fn=_synth_repair,
        on_token=tokens.append,
        cancel_event=cancel_evt,
    )
    assert saw_pass1_token_cb == [False, False]
    assert saw_cancel_evt == [True, True]
    assert res.self_repair_attempted is True
    assert res.self_repair_succeeded is True
    assert res.blocked_by_guardrail is False
    emitted = "".join(tokens)
    assert "ADP 25 wt%" not in emitted
    assert "320 °C" not in emitted
    assert "ADP 10 wt%" in emitted

    # Persistent blocker over SSE must emit zero dangerous Pass-1 bytes and preserve proposal_revised.
    def _always_bad(
        _sys: str,
        _prompt: str,
        *,
        on_token: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> str:
        bad = "### 方案 1\n- PA66 55 wt% + GF30 30 wt% + ADP 25 wt%\n- 熔体温度 315-290-280 °C\n"
        if on_token is not None:
            on_token(bad)
        return bad

    class _StubService:
        def __init__(self) -> None:
            self._experiment_advisor_fn = _always_bad
            self._synthesize_fn = None
            self._closed = False

        def get_project_snapshot(
            self,
            project_code: str,
            *,
            caller_scope_filter: str = "public",
        ) -> object:
            return snap if project_code == "w115_pa66_fr" else None

        def close(self) -> None:
            self._closed = True

    app = create_app(service=_StubService(), enable_mcp_http=False)
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/projects/w115_pa66_fr/advise/stream",
            json={
                "query": "下一轮方案",
                "caller_scope_filter": "project:w115_pa66_fr",
                "include_literature": False,
            },
        )
        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)

    token_text = "".join(str(data["delta"]) for name, data in events if name == "token")
    assert token_text.startswith("[GUARDRAIL BLOCKED]")
    assert "### 方案 1\n- PA66 55 wt% + GF30 30 wt% + ADP 25 wt%" not in token_text
    names = [name for name, _ in events]
    assert "proposal_revised" in names
    rev = next(data for name, data in events if name == "proposal_revised")
    assert rev["blocked_by_guardrail"] is True
    assert rev["self_repair_attempted"] is True
    assert rev["self_repair_succeeded"] is False


def test_mode_d_guardrail_bypasses_and_false_positive_hardening() -> None:
    snap = compute_project_analysis(
        _make_pa66_project(),
        _make_runs(3),
        project_id="p_w115_g",
        scope_tag="project:w115_pa66_fr",
    )
    refs = [
        ExternalLiteratureRef(
            doc_id="doc1",
            block_id="blk1",
            page_no=1,
            excerpt="PA66 FR study",
        )
    ]

    # Comma-separated historical lead-ins with no verb must still audit proposed recipes.
    for text in (
        "### 方案 1\n- 基于 Run-01，PA66 55 wt% + GF 30 wt% + ADP 25 wt%\n",
        "### 方案 1\n- 相比 Run-01，PA66 55 wt% + GF 30 wt% + ADP 25 wt%\n",
        "### 方案 1\n- 对比 Run-01, PA66 55 wt% + GF 30 wt% + ADP 25 wt%\n",
    ):
        codes = {w.code for w in audit_proposal_guardrails(text, snap, literature_refs=refs)}
        assert "formulation_wt_sum_violation" in codes, f"bypass missed: {text!r}"

    # Pure historical statements must NOT be flagged.
    hist_ok = (
        "## 3. 下一轮对照实验建议方案\n"
        "- Run-01 实测冲击 10 kJ/m²，相比 Run-01，缺口冲击提升 20%，避免采用 Run-02 红线。\n"
    )
    assert not any(
        w.code == "formulation_wt_sum_violation"
        for w in audit_proposal_guardrails(hist_ok, snap, literature_refs=refs)
    )

    # Reverse 3+ segment hyphen temp zones must trigger constraint_temp_exceeded.
    for profile in ("315-290-280 °C", "320-300-280℃"):
        text = f"### 方案 1\n- 机筒温区 {profile}，PA66 60 wt% + GF 30 wt% + ADP 10 wt%\n"
        codes = {w.code for w in audit_proposal_guardrails(text, snap, literature_refs=refs)}
        assert "constraint_temp_exceeded" in codes, f"temp profile missed: {profile!r}"

    # Normal 2-segment temperature range under limit must NOT trigger.
    safe_range = (
        "### 方案 1\n- 机筒温度 260-280 °C，PA66 60 wt% + GF 30 wt% + ADP 10 wt%（避免 Run-02 红线）\n"
    )
    assert not any(
        w.code == "constraint_temp_exceeded"
        for w in audit_proposal_guardrails(safe_range, snap, literature_refs=refs)
    )

    # Deltas and enumerated gradient options must NOT cause false wt% sum violations.
    fp_safe = (
        "## 3. 下一轮对照实验建议方案\n"
        "### 方案 1\n"
        "- PA66 55 wt% + GF 30 wt% + ADP 10 wt% + POE-g-MAH 5 wt%（变化量 +2 wt% / -2 wt%）\n"
        "- 建议考察 ADP 梯度 10 wt%、12 wt%、14 wt%，对比两档增减 2 wt%。\n"
        "- 避免采用 Run-02 红线高添加量。\n"
    )
    assert not any(
        w.code == "formulation_wt_sum_violation"
        for w in audit_proposal_guardrails(fp_safe, snap, literature_refs=refs)
    )

    # True 101 / 99 / 105 / 110 wt% violations remain hard-blocked.
    for adp in (16, 14, 20, 25):
        bad = f"### 方案 1\n- PA66 55 wt% + GF 30 wt% + ADP {adp} wt%\n"
        warnings = audit_proposal_guardrails(bad, snap, literature_refs=refs)
        assert any(
            w.code == "formulation_wt_sum_violation" and w.severity == "blocker"
            for w in warnings
        ), f"failed to block total={85 + adp} wt%"


def test_w115_toxic_review_b1_m2_m5_advisor_regressions() -> None:
    snap = compute_project_analysis(
        _make_pa66_project(),
        _make_runs(3),
        project_id="p_w115_tr",
        scope_tag="project:w115_pa66_fr",
    )
    refs = [
        ExternalLiteratureRef(
            doc_id="doc1",
            block_id="blk1",
            page_no=1,
            excerpt="PA66 FR study",
        )
    ]

    # [B1] 1) (合计 50 wt%) must NOT sum [40, 10, 50] -> 100 wt% bypass.
    w_50 = [
        w
        for w in audit_proposal_guardrails(
            "### 方案 1\n- PA66 40 wt% + GF 10 wt% (合计 50 wt%)\n", snap, literature_refs=refs
        )
        if w.code == "formulation_wt_sum_violation"
    ]
    assert len(w_50) == 1 and w_50[0].severity == "blocker"
    assert "50 wt%" in w_50[0].message
    assert "100 wt%" not in w_50[0].message.split("expected")[0]

    # [B1] 2) (合计 90 wt%) must NOT double-count to 180 wt%.
    w_90 = [
        w
        for w in audit_proposal_guardrails(
            "### 方案 1\n- PA66 60 wt% + GF 30 wt% (合计 90 wt%)\n", snap, literature_refs=refs
        )
        if w.code == "formulation_wt_sum_violation"
    ]
    assert len(w_90) == 1 and w_90[0].severity == "blocker"
    assert "90 wt%" in w_90[0].message
    assert "180 wt%" not in w_90[0].message

    # [B1] 3) (合计 60 wt% + 40 wt% = 100 wt%) must NOT triple-count to 300 wt%.
    w_expr_ok = [
        w
        for w in audit_proposal_guardrails(
            "### 方案 1\n- PA66 60 wt% + GF 40 wt% (合计 60 wt% + 40 wt% = 100 wt%)\n",
            snap,
            literature_refs=refs,
        )
        if w.code == "formulation_wt_sum_violation"
    ]
    assert w_expr_ok == []

    # [B1] 4) Markdown bold (**合计**：100 wt%) must NOT double-count to 200 wt%.
    w_bold_ok = [
        w
        for w in audit_proposal_guardrails(
            "### 方案 1\n- PA66 60 wt% + GF 40 wt%（**合计**：100 wt%）\n",
            snap,
            literature_refs=refs,
        )
        if w.code == "formulation_wt_sum_violation"
    ]
    assert w_bold_ok == []

    # [B1] bonus: contradictory declared total on a 100 wt% recipe must still block.
    w_contra = [
        w
        for w in audit_proposal_guardrails(
            "### 方案 1\n- PA66 60 wt% + GF 40 wt%（**合计**：95 wt%）\n",
            snap,
            literature_refs=refs,
        )
        if w.code == "formulation_wt_sum_violation"
    ]
    assert len(w_contra) == 1 and "95 wt%" in w_contra[0].message

    # [M1] Component-scoped total nouns & bare-% deviation notes must NOT false-positive.
    for valid_note in (
        "### 方案 1\n- PA66 65 wt% + GF 25 wt% + 阻燃剂总量 10 wt%\n",
        "### 方案 1\n- PA66 60 wt% + GF 25 wt% + 助剂合计 15 wt%\n",
        "### 方案 1\n- PA66 60 wt% + GF 30 wt% + 阻燃剂 10 wt%（总计约 2% 偏差）\n",
        "### 方案 1\n- 填料总量约 20%\n",
    ):
        assert not any(
            w.code == "formulation_wt_sum_violation"
            for w in audit_proposal_guardrails(valid_note, snap, literature_refs=refs)
        ), f"M1 false positive on: {valid_note!r}"

    # [M2] '/' inside material names or '微调' verb must NOT exempt non-conserving recipes.
    for bypass in (
        "### 方案 1\n- PA66 60 wt%、GF/CF 30 wt%\n",
        "### 方案 1\n- 方案A：PA66 60 wt%、GF 25 wt%、微调助剂 5 wt%\n",
    ):
        codes = {w.code for w in audit_proposal_guardrails(bypass, snap, literature_refs=refs)}
        assert "formulation_wt_sum_violation" in codes, f"M2 bypass missed: {bypass!r}"

    # [M2] Pure single-component gradient list must still NOT false-positive.
    grad_ok = "### 方案 1\n- 阻燃剂添加量设为 10 wt%、15 wt%、20 wt% 梯度对比。\n"
    assert not any(
        w.code == "formulation_wt_sum_violation"
        for w in audit_proposal_guardrails(grad_ok, snap, literature_refs=refs)
    )

    # [m5] Mixed '/' + '-' temp profile & descending 2-segment over-temp zone must block.
    for profile in ("320/310/280-270 °C", "320-280 °C"):
        text = f"### 方案 1\n- 机筒温区 {profile}，PA66 60 wt% + GF 30 wt% + ADP 10 wt%\n"
        codes = {w.code for w in audit_proposal_guardrails(text, snap, literature_refs=refs)}
        assert "constraint_temp_exceeded" in codes, f"m5 temp profile missed: {profile!r}"

    # [m5] Comma lead-in with '与'-joined recipe list must still audit wt% sum.
    yu_bypass = "### 方案 1\n- 基于 Run-01，PA66 55 wt% 与 GF 30 wt% 与 ADP 25 wt%\n"
    assert any(
        w.code == "formulation_wt_sum_violation"
        for w in audit_proposal_guardrails(yu_bypass, snap, literature_refs=refs)
    )


def test_doe_ordinal_small_sample_gate_and_8dim_condition_bucket() -> None:
    proj = _make_pa66_project()
    snap_small = compute_project_analysis(
        proj,
        _make_runs(3),
        project_id="p_s3",
        scope_tag="project:w115_pa66_fr",
    )
    doe_small = generate_doe_recommendation(snap_small, method="rsm_ccd", max_candidates=4)
    assert doe_small.n_runs_used == 3
    assert doe_small.confidence == "low"
    assert doe_small.surrogate_model == "heuristic_screening"
    assert doe_small.ul94_modeling == "insufficient_samples"
    assert any("OrdinalCumulativeLogistic" in n for n in doe_small.notes)

    # With sufficient runs (n=8 active, >= 6 and > k), ordinal modeling IS enabled.
    snap_large = compute_project_analysis(
        proj,
        _make_runs(9),  # Run-02 failed -> 8 active runs >= 6 and > k
        project_id="p_s9",
        scope_tag="project:w115_pa66_fr",
    )
    doe_large = generate_doe_recommendation(snap_large, max_candidates=4)
    assert doe_large.ul94_modeling == "ordinal_cumulative_logistic"

    # Full 8-dim condition bucket distinguishes temp, humidity, freq, and specimen_code.
    base = SimpleNamespace(
        property_name_std="notched_impact_kj_m2",
        condition_state="dry",
        test_standard_family="ISO_179",
        test_standard_raw="ISO 179",
        condition_temp_c=23.0,
        condition_humidity_pct=50.0,
        condition_thickness_mm=4.0,
        condition_load_mpa=None,
        condition_frequency_hz=1000.0,
        specimen_code="1A",
    )
    diff_temp = SimpleNamespace(**{**base.__dict__, "condition_temp_c": -40.0})
    diff_hum = SimpleNamespace(**{**base.__dict__, "condition_humidity_pct": 0.0})
    diff_freq = SimpleNamespace(**{**base.__dict__, "condition_frequency_hz": 1_000_000.0})
    diff_spec = SimpleNamespace(**{**base.__dict__, "specimen_code": "1B"})

    bucket_base = _prop_cond_bucket(base)
    assert len(bucket_base) == 8
    assert bucket_base != _prop_cond_bucket(diff_temp)
    assert bucket_base != _prop_cond_bucket(diff_hum)
    assert bucket_base != _prop_cond_bucket(diff_freq)
    assert bucket_base != _prop_cond_bucket(diff_spec)

    # _select_condition_matched_props must NOT mix 23°C with -40°C.
    r1 = SimpleNamespace(properties=[base])
    r2 = SimpleNamespace(properties=[base])
    r3 = SimpleNamespace(properties=[diff_temp])
    spec = TargetSpecItem(
        property_name_std="notched_impact_kj_m2",
        op=">=",
        target_value=10.0,
        unit="kJ/m2",
        condition_state="dry",
    )
    matched = _select_condition_matched_props(spec, [r1, r2, r3])  # type: ignore[list-item]
    assert matched[0] is base
    assert matched[1] is base
    assert matched[2] is None


def _make_fact(
    grade_id: str,
    prop: str,
    val: float,
    *,
    temp_c: float | None = None,
    humidity_pct: float | None = None,
    freq_hz: float | None = None,
    specimen_code: str | None = None,
) -> GatedPropertyFact:
    return GatedPropertyFact(
        prop_id=f"{grade_id}_{prop}_{temp_c}_{humidity_pct}_{freq_hz}_{specimen_code}",
        doc_id="doc_1",
        doc_revision="rev1",
        block_id="blk_1",
        grade_id=grade_id,
        canonical_grade=grade_id,
        polymer_family="PA66",
        manufacturer="ACME",
        property_category="mechanical",
        property_name_std=prop,
        property_name_raw=prop,
        value_role="typical",
        raw_value_str=str(val),
        raw_unit="kJ/m2",
        value_relation="eq",
        si_lower=val,
        si_lower_inclusive=True,
        si_upper=val,
        si_upper_inclusive=True,
        is_approximate=False,
        si_unit="kJ/m2",
        enum_value_std=None,
        trust_level="expert_verified",
        review_status="verified",
        scope_tag="public",
        match_certainty="strict_guaranteed",
        predicate_idx=0,
        conditions=ConditionEcho(
            condition_state="dry",
            test_standard_family="ISO_179",
            condition_temp_c=temp_c,
            condition_humidity_pct=humidity_pct,
            condition_frequency_hz=freq_hz,
            specimen_code=specimen_code,
        ),
        citation=CellCitation(
            doc_id="doc_1",
            block_id="blk_1",
            evidence_quote="q",
            evidence_page=1,
        ),
    )


def test_pg_gate_pareto_condition_key_prevents_cross_regime_dominance() -> None:
    g_a_23 = _make_fact(
        "G_A", "notched_impact_kj_m2", 15.0, temp_c=23.0, freq_hz=1000.0, specimen_code="1A"
    )
    g_b_m40 = _make_fact(
        "G_B", "notched_impact_kj_m2", 8.0, temp_c=-40.0, freq_hz=1000.0, specimen_code="1A"
    )
    g_b_1mhz = _make_fact(
        "G_B", "notched_impact_kj_m2", 8.0, temp_c=23.0, freq_hz=1_000_000.0, specimen_code="1A"
    )
    g_b_1b = _make_fact(
        "G_B", "notched_impact_kj_m2", 8.0, temp_c=23.0, freq_hz=1000.0, specimen_code="1B"
    )
    g_b_hum = _make_fact(
        "G_B",
        "notched_impact_kj_m2",
        8.0,
        temp_c=23.0,
        humidity_pct=50.0,
        freq_hz=1000.0,
        specimen_code="1A",
    )

    k_a = _pareto_condition_key(g_a_23)
    assert k_a != _pareto_condition_key(g_b_m40)
    assert k_a != _pareto_condition_key(g_b_1mhz)
    assert k_a != _pareto_condition_key(g_b_1b)
    assert k_a != _pareto_condition_key(g_b_hum)

    q = MultiPropertyFilterQuery(
        polymer_family="PA66",
        predicates=[
            PropertyPredicate(
                property_name_std="notched_impact_kj_m2",
                comparator="gte",
                value_si=5.0,
            ),
            PropertyPredicate(
                property_name_std="tensile_strength",
                comparator="gte",
                value_si=50.0,
            ),
        ],
        compute_pareto=True,
    )
    # Incompatible temp regimes: neither dominates the other.
    assert _compute_pareto_grade_ids([g_a_23, g_b_m40], q) == ["G_A", "G_B"]


@pytest.mark.parametrize(
    "query",
    [
        "聚苯硫醚 拉伸强度 >= 120 MPa",
        "聚对苯二甲酸丁二醇酯 拉伸强度 >= 50 MPa",
        "聚醚酰亚胺 拉伸强度 >= 100 MPa",
        "液晶聚合物 拉伸强度 >= 150 MPa",
        "聚四氟乙烯 熔点 >= 300 °C",
        "聚甲基丙烯酸甲酯 拉伸强度 >= 60 MPa",
        "聚醚砜 拉伸强度 >= 70 MPa",
        "聚苯砜 拉伸强度 >= 70 MPa",
        "聚邻苯二甲酰胺 拉伸强度 >= 180 MPa",
        "尼龙12 熔点 >= 170 °C",
        "尼龙 12 熔点 >= 170 °C",
        "PA 12 熔点 >= 170 °C",
        "尼龙46 熔点 >= 280 °C",
        "尼龙 46 熔点 >= 280 °C",
        "PA 46 熔点 >= 280 °C",
        "尼龙612 拉伸强度 >= 60 MPa",
        "PA 612 拉伸强度 >= 60 MPa",
        "尼龙9T 熔点 >= 290 °C",
        "PA 9T 熔点 >= 290 °C",
        "尼龙10T 熔点 >= 290 °C",
        "PA 10T 熔点 >= 290 °C",
        "PA66 或 PPA 拉伸强度 >= 150 MPa",
        "聚碳酸酯或聚苯硫醚拉伸强度 >= 60 MPa",
    ],
)
def test_router_chinese_and_mixed_unsupported_families_fail_closed(query: str) -> None:
    with pytest.raises(StructuredParseError, match="unsupported_polymer_family"):
        parse_structured_query(query)


def test_router_mode_b_range_and_span_fixes() -> None:
    # Mode C with unsupported family ONLY in the mechanism suffix still parses cleanly.
    c_query = "筛选干态拉伸强度 >= 150 MPa 的 PA66 牌号，并解释 PETG 和 PPS 的增韧机理？"
    assert route_query(c_query).mode == "C"
    parsed_c = parse_structured_query(c_query)
    assert parsed_c.polymer_family == "PA66"

    # Bare prose word "范围" on pure mechanism question stays on Mode B.
    assert route_query("为什么阻燃剂 wt% 范围不同会影响阻燃机理？").mode == "B"
    assert route_query("请解释加工温度范围对 PA66 结晶行为的影响机理").mode == "B"

    # 24-char span in "如何随...变化" stays on Mode B.
    long_span_q = "UL94 阻燃等级如何随试样厚度（0.8 mm、1.6 mm、3.0 mm）变化？"
    decision = route_query(long_span_q)
    assert decision.has_mechanism_intent is True
    assert decision.mode == "B"


def test_answerer_linter_extended_units_and_10x_scale_mismatch() -> None:
    # 10x scale mismatch (500 MPa vs 50 MPa) -> CRITICAL.
    passages_stress = [
        {"doc_id": "d1", "block_id": "b1", "page_no": 1, "body_text": "Tensile strength is 50 MPa."}
    ]
    alerts_10x = lint_draft_against_passages("拉伸强度为 500 MPa [d1|b1|p.1]。", passages_stress)
    assert any("CRITICAL unit scale mismatch" in a for a in alerts_10x)

    # [M4] Temperature is an affine scale: 23 °C vs 230 °C must NOT raise CRITICAL 10x mismatch.
    passages_temp = [
        {"doc_id": "d3", "block_id": "b3", "page_no": 1, "body_text": "Tested at 23 °C."}
    ]
    alerts_temp = lint_draft_against_passages("加工温度为 230 °C [d3|b3|p.1]。", passages_temp)
    assert not any("CRITICAL unit scale mismatch" in a for a in alerts_temp)

    # Valid conversions for newly added units must NOT trigger CRITICAL alerts.
    passages_units = [
        {
            "doc_id": "d2",
            "block_id": "b2",
            "page_no": 2,
            "body_text": (
                "Tested at 23 °C (73.4 °F, 296.15 K), stress 1000 psi (6.89 MPa), "
                "5 phr stabilizer, CTE 50 ppm/K, resistivity 1e14 Ohm*cm, "
                "screw speed 300 rpm, feed rate 15 kg/h."
            ),
        }
    ]
    draft_ok = (
        "测试温度 296.15 K（73.4 °F，23 ℃），应力 6.89 MPa（1000 psi），"
        "稳定剂 5 phr，CTE 50 ppm/K，电阻率 1e14 Ω·cm，转速 300 rpm，喂料 15 kg/h [d2|b2|p.2]。"
    )
    alerts_ok = lint_draft_against_passages(draft_ok, passages_units)
    assert not any("CRITICAL" in a for a in alerts_ok)
    assert math.isclose(1000.0 * 6894.757293168 / 1e6, 6.894757293168, rel_tol=1e-6)
