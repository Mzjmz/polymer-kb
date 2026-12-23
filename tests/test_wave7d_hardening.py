"""Offline unit tests for Wave 7D Track 1 (W7D-01) hardening fixes."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any, Self

import pytest
from pydantic import BaseModel, Field, ValidationError

from polymer_kb import cli as cli_mod
from polymer_kb.api.schemas import (
    AnswerRequest,
    ConversationTurnPayload,
    ExperimentAdviseRequest,
    LiteratureSearchRequest,
    RoutedQueryRequest,
)
from polymer_kb.experiments.advisor import audit_proposal_guardrails
from polymer_kb.experiments.analytics import compute_project_analysis
from polymer_kb.experiments.models import (
    FormulationComponentInput,
    OutcomeNoteInput,
    ProjectSpecInput,
    RunPropertySummary,
    RunSummary,
    TargetSpecItem,
)
from polymer_kb.ingestion.pipeline import _DOC_TYPES, DocumentMetadata, _parser
from polymer_kb.ingestion.verifier import _effective_allow_plus_minus


def _demo_snapshot() -> Any:
    project = ProjectSpecInput(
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
        ],
        constraints={"max_melt_temp_c": 300},
    )
    runs = [
        RunSummary(
            run_id="run_d1",
            run_code="Run-01",
            parent_run_code=None,
            run_date="2026-03-01",
            overall_status="partial",
            formulation=[
                FormulationComponentInput(
                    component_role="matrix",
                    material_name="PA66 Neat Resin",
                    amount_value=57.5,
                    amount_unit="wt%",
                ),
                FormulationComponentInput(
                    component_role="filler",
                    material_name="Chopped E-Glass Fiber",
                    amount_value=30.0,
                    amount_unit="wt%",
                ),
                FormulationComponentInput(
                    component_role="flame_retardant",
                    material_name="ADP",
                    amount_value=12.0,
                    amount_unit="wt%",
                ),
                FormulationComponentInput(
                    component_role="antioxidant",
                    material_name="Irganox 1098",
                    amount_value=0.5,
                    amount_unit="wt%",
                ),
            ],
            process_params=[],
            properties=[
                RunPropertySummary(
                    prop_id="p1",
                    property_name_std="tensile_strength",
                    si_lower=150.0,
                    si_upper=150.0,
                    si_unit="MPa",
                    condition_state="dry",
                ),
            ],
            outcomes=[
                OutcomeNoteInput(
                    outcome_type="observation",
                    severity="info",
                    summary_text="Baseline run.",
                ),
            ],
        ),
    ]
    return compute_project_analysis(
        project,
        runs,
        project_id="prj_demo",
        scope_tag="project:pa66_fr_demo",
    )


def test_advisor_table_cross_column_and_cross_sentence_wt_isolation() -> None:
    snapshot = _demo_snapshot()

    # Valid multi-column table row with historical comparison in rationale column must NOT merge.
    good_table = (
        "### 方案 A\n"
        "| 方案 | 推荐配方 | 调整依据 |\n"
        "| --- | --- | --- |\n"
        "| 方案A | PA66 51.5 wt% + GF 30 wt% + ADP 12 wt% + POE 5 wt% + SMA 1 wt% + AO 0.5 wt% "
        "| 较 Run-02 (ADP 16 wt%, PA66 48.5 wt%) 降低 ADP 并保持 POE 5 wt% |\n"
        "| 方案B | PA66 51.5 wt% + GF 30 wt% + ADP 12 wt% + POE 5 wt% + SMA 1 wt% + AO 0.5 wt% "
        "| 较 Run-02（ADP 16 wt%、PA66 48.5 wt%）调整 POE 5 wt% [外部文献|doc1|blk1|p.3] |\n"
    )
    assert not any(
        w.code == "formulation_wt_sum_violation"
        for w in audit_proposal_guardrails(good_table, snapshot)
    )

    # Prose line with recipe before `。` and historical reference after `。` must NOT merge.
    good_prose = (
        "### 方案 A\n"
        "- 建议配方：PA66 51.5 wt% + GF 30 wt% + ADP 12 wt% + POE 5 wt% + SMA 1 wt% + AO 0.5 wt%。"
        "较 Run-02 (ADP 16 wt%, PA66 48.5 wt%) 降低 ADP 并保持 POE 5 wt%。\n"
        "- PA66 51.5 wt% + GF 30 wt% + ADP 12 wt% + POE 5 wt% + SMA 1 wt% + AO 0.5 wt%"
        "（较 Run-02 ADP 16 wt% 降低）\n"
    )
    assert not any(
        w.code == "formulation_wt_sum_violation"
        for w in audit_proposal_guardrails(good_prose, snapshot)
    )

    # Invalid recipe inside a table row MUST still raise formulation_wt_sum_violation (90 wt%).
    bad_table_row = (
        "### 方案 1\n"
        "| 方案1 | PA66 50 wt% + GF 30 wt% + ADP 10 wt% | 配方不足100% |\n"
    )
    bad_row_warnings = audit_proposal_guardrails(bad_table_row, snapshot)
    assert any(
        w.code == "formulation_wt_sum_violation" and "90" in w.message
        for w in bad_row_warnings
    )

    # Multi-row single-component table summing to 95 wt% MUST raise formulation_wt_sum_violation.
    bad_component_table = (
        "### 方案 2\n"
        "| 组分 | 用量 | 作用 |\n"
        "| --- | --- | --- |\n"
        "| PA66 | 50 wt% | 基体 |\n"
        "| GF | 30 wt% | 增强 |\n"
        "| ADP | 15 wt% | 阻燃 |\n"
    )
    bad_comp_warnings = audit_proposal_guardrails(bad_component_table, snapshot)
    assert any(
        w.code == "formulation_wt_sum_violation" and "95" in w.message
        for w in bad_comp_warnings
    )

    # Multi-row bullet list summing to 95 wt% MUST still raise formulation_wt_sum_violation.
    bad_bullets = (
        "### 方案 3\n"
        "- PA66 50 wt%\n"
        "- GF 30 wt%\n"
        "- ADP 15 wt%\n"
    )
    bad_bullet_warnings = audit_proposal_guardrails(bad_bullets, snapshot)
    assert any(
        w.code == "formulation_wt_sum_violation" and "95" in w.message
        for w in bad_bullet_warnings
    )


def test_advisor_temp_guardrail_skips_bare_grade_suffix_c() -> None:
    snapshot = _demo_snapshot()  # max_melt_temp_c = 300

    grade_codes = (
        "### 方案 1\n"
        "- 使用 GF 305C grade 与 E-glass 305C 增强。\n"
        "- 尝试 PA66 305C 牌号 和 Zytel 305C 树脂，以及 PA66 305C-BK。\n"
        "- 熔体温度控制在 290 °C。\n"
    )
    assert not any(
        w.code == "constraint_temp_exceeded"
        for w in audit_proposal_guardrails(grade_codes, snapshot)
    )

    real_temps = (
        "### 方案 1\n"
        "- 对比 305 °C、306℃、307 C。\n"
        "- 熔体温度 308C。\n"
        "- melt temp 309C。\n"
        "- barrel_temp=310C。\n"
    )
    warnings = [
        w.message
        for w in audit_proposal_guardrails(real_temps, snapshot)
        if w.code == "constraint_temp_exceeded"
    ]
    joined = " | ".join(warnings)
    for expected in ("305 °C", "306 °C", "307 °C", "308 °C", "309 °C", "310 °C"):
        assert expected in joined, f"Expected {expected!r} in {joined!r}"


def test_advisor_inverted_phr_matrix_detection() -> None:
    snapshot = _demo_snapshot()

    bad_phr = (
        "### 方案 1\n"
        "- 120 phr PA66 + 15 phr ADP\n"
    )
    bad_warnings = audit_proposal_guardrails(bad_phr, snapshot)
    assert any(
        w.code == "formulation_phr_matrix_violation" and "120" in w.message
        for w in bad_warnings
    )

    bad_zh_phr = (
        "### 方案 2\n"
        "- 120 phr 环氧树脂 + 27 phr DDM\n"
    )
    assert any(
        w.code == "formulation_phr_matrix_violation" and "120" in w.message
        for w in audit_proposal_guardrails(bad_zh_phr, snapshot)
    )

    valid_cases = (
        "### 方案 1\n- 100 phr PA66 + 15 phr ADP\n",
        "### 方案 2\n- PA66 100 phr + 15 phr ADP\n",
        "### 方案 3\n- 添加 15 phr 阻燃剂至 PA66\n",
        "### 方案 4\n- 15 phr ADP into PA66\n",
        "### 方案 5\n- 15 phr 阻燃剂加入 PA66\n",
        "### 方案 6\n- 15 phr GF (in PA66)\n",
    )
    for text in valid_cases:
        assert not any(
            w.code == "formulation_phr_matrix_violation"
            for w in audit_proposal_guardrails(text, snapshot)
        ), f"Unexpected phr violation for: {text!r}"


def test_cli_exp_import_sync_scopes_doc_ids_and_skips_when_zero_enqueued(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    xlsx_path = tmp_path / "exp.xlsx"
    xlsx_path.write_bytes(b"placeholder")

    class _FakeImportResult(BaseModel):
        project_code: str = "alpha_proj"
        scope_tag: str = "project:alpha_proj"
        valid: bool = True
        runs_imported: int = 2
        properties_imported: int = 4
        outcomes_imported: int = 1
        outbox_enqueued: int = 2
        issues: list[Any] = Field(default_factory=list)

    importer_mod = types.ModuleType("polymer_kb.experiments.importer")
    current_result: dict[str, _FakeImportResult] = {"value": _FakeImportResult()}
    importer_mod.import_experiment_file = lambda *_a, **_k: current_result["value"]  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "polymer_kb.experiments.importer", importer_mod)

    executed_sql: list[tuple[str, dict[str, Any]]] = []

    class _FakeResultCursor:
        def fetchall(self) -> list[dict[str, str]]:
            return [{"doc_id": "doc_exp_a1"}, {"doc_id": "doc_exp_a2"}]

    class _FakeConn:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

        def execute(self, sql: str, params: dict[str, Any]) -> _FakeResultCursor:
            executed_sql.append((sql, params))
            return _FakeResultCursor()

    db_mod = types.ModuleType("polymer_kb.db")
    db_mod.connect = lambda _url=None: _FakeConn()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "polymer_kb.db", db_mod)

    sync_calls: list[tuple[str, bool, list[str] | None]] = []

    class _FakeSummary:
        failed_chunks = 0

        def as_dict(self) -> dict[str, Any]:
            return {"claimed_chunks": 2, "failed_chunks": 0}

    def fake_scoped_sync(
        target: Any,
        *,
        direct: bool = False,
        doc_ids: list[str] | None = None,
    ) -> _FakeSummary:
        sync_calls.append((target.db_name, direct, list(doc_ids) if doc_ids is not None else None))
        return _FakeSummary()

    monkeypatch.setattr("polymer_kb.cli._sync_outbox_for_target", fake_scoped_sync)

    # 1) When outbox_enqueued > 0, query current project LAB_EXPERIMENT doc_ids and pass them.
    assert (
        cli_mod.main(
            ["exp-import", "--profile", "stress100", "--sync", "--direct", str(xlsx_path)]
        )
        == 0
    )
    assert len(executed_sql) == 1
    sql, params = executed_sql[0]
    assert "scope_tag = %(scope_tag)s" in sql
    assert "doc_type = 'LAB_EXPERIMENT'" in sql
    assert params == {"scope_tag": "project:alpha_proj"}
    assert sync_calls == [("polymer_kb_stress100", True, ["doc_exp_a1", "doc_exp_a2"])]

    # 2) When outbox_enqueued == 0, skip calling sync/worker.drain entirely.
    executed_sql.clear()
    sync_calls.clear()
    current_result["value"] = _FakeImportResult(outbox_enqueued=0)
    assert (
        cli_mod.main(["exp-import", "--profile", "stress100", "--sync", str(xlsx_path)]) == 0
    )
    assert executed_sql == []
    assert sync_calls == []


def test_cli_sync_outbox_for_target_passes_doc_ids_and_handles_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drain_calls: list[Any] = []

    class _FakeClient:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            pass

        def close(self) -> None:
            pass

    class _FakeStore:
        def close(self) -> None:
            pass

    class _FakeWorker:
        def __init__(self, _db_url: str, _store: Any, _embed_fn: Any) -> None:
            pass

        def drain(self, *, doc_ids: Any = None) -> dict[str, int]:
            drain_calls.append(doc_ids)
            return {"claimed_chunks": 1, "failed_chunks": 0}

    monkeypatch.setattr("polymer_kb.cli.DashScopeClient", _FakeClient)
    monkeypatch.setattr("polymer_kb.sync.create_index_store", lambda *_a, **_k: _FakeStore())
    monkeypatch.setattr("polymer_kb.sync.worker.MilvusSyncWorker", _FakeWorker)
    monkeypatch.setattr(
        "polymer_kb.sync.worker.dashscope_embedder",
        lambda _client: (lambda texts: []),
    )

    target = cli_mod.resolve_profile_target(profile="stress100")

    # Empty doc_ids short-circuits without calling worker.drain().
    empty_summary = cli_mod._sync_outbox_for_target(target, doc_ids=[])
    assert empty_summary.claimed_chunks == 0
    assert drain_calls == []

    # Non-empty doc_ids forwards tuple to worker.drain(doc_ids=...).
    cli_mod._sync_outbox_for_target(target, doc_ids=["doc_a", "doc_b"])
    assert drain_calls == [("doc_a", "doc_b")]

    # doc_ids=None remains backward compatible (no doc_ids override).
    cli_mod._sync_outbox_for_target(target)
    assert drain_calls == [("doc_a", "doc_b"), None]


def test_api_request_schemas_strip_and_reject_blank_queries() -> None:
    models = (
        LiteratureSearchRequest,
        RoutedQueryRequest,
        AnswerRequest,
        ConversationTurnPayload,
        ExperimentAdviseRequest,
    )
    for model_cls in models:
        parsed = model_cls(query="   Zytel 70G33L   ")
        assert parsed.query == "Zytel 70G33L"
        for blank in ("", "   ", "\t\n  "):
            with pytest.raises(ValidationError):
                model_cls(query=blank)


def test_pipeline_doc_types_scope_tag_and_plus_minus_gate() -> None:
    assert _DOC_TYPES == frozenset({"TDS", "PAPER", "PATENT", "LAB_EXPERIMENT", "PROJECT_REPORT"})

    parser = _parser()
    for doc_type in ("LAB_EXPERIMENT", "PROJECT_REPORT"):
        args = parser.parse_args(["ingest", "dummy.pdf", "--doc-type", doc_type])
        assert args.doc_type == doc_type

    # 64-char project:<code> scope_tag is accepted.
    max_scope = "project:" + "a" * (64 - len("project:"))
    assert len(max_scope) == 64
    meta = DocumentMetadata(doc_type="PROJECT_REPORT", scope_tag=max_scope)
    assert meta.scope_tag == max_scope

    # >64-char scope_tag, blank/whitespace, and NUL bytes are rejected.
    with pytest.raises(ValueError, match="64"):
        DocumentMetadata(doc_type="PROJECT_REPORT", scope_tag="project:" + "a" * 57)
    with pytest.raises(ValueError, match="64"):
        DocumentMetadata(doc_type="PROJECT_REPORT", scope_tag=" " * 65)
    with pytest.raises(ValueError, match="64"):
        DocumentMetadata(doc_type="PROJECT_REPORT", scope_tag=" " + "project:" + "a" * 56 + " ")
    with pytest.raises(ValueError, match="blank"):
        DocumentMetadata(doc_type="PROJECT_REPORT", scope_tag="")
    with pytest.raises(ValueError, match="blank"):
        DocumentMetadata(doc_type="PROJECT_REPORT", scope_tag="   ")
    with pytest.raises(ValueError, match="NUL"):
        DocumentMetadata(doc_type="LAB_EXPERIMENT", scope_tag="project:bad\x00tag")

    # allow_paper_plus_minus ONLY applies to PAPER, never PROJECT_REPORT / LAB_EXPERIMENT / TDS / PATENT.
    class _StubCtx:
        allow_sample_codes = True

    assert _effective_allow_plus_minus(
        _StubCtx(),  # type: ignore[arg-type]
        allow_paper_plus_minus=True,
        doc_type="PAPER",
    ) is True
    for non_paper in ("TDS", "PATENT", "LAB_EXPERIMENT", "PROJECT_REPORT"):
        assert _effective_allow_plus_minus(
            _StubCtx(),  # type: ignore[arg-type]
            allow_paper_plus_minus=True,
            doc_type=non_paper,
        ) is False


def test_adversarial_audit_wt_sum_bypass_repros() -> None:
    snapshot = _demo_snapshot()

    invalid_repros = (
        "### 方案 1\n| 方案1 | 较 Run-02 调整：PA66 50 wt% + GF 30 wt% + ADP 10 wt% | 理由 |",
        "### 方案 1\n| 方案1 | 基于 Run-03 配方：PA66 50 wt% + GF 30 wt% + ADP 10 wt% | 理由 |",
        "### Scheme 1\n| Scheme 1 | PA66 50 wt% + GF 30 wt% + ADP 10 wt% vs Run-02 | reason |",
        "### Scheme 1\n| Scheme 1 | PA66 50 wt% + GF 30 wt% + ADP 10 wt% compared to Run-02 | reason |",
        "### 方案 1\n- 较 Run-02 调整：PA66 50 wt% + GF 30 wt% + ADP 10 wt%",
        "### 方案 1\n- 基于 Run-03：PA66 50 wt% + GF 30 wt% + ADP 10 wt%",
        "### 方案 1\n| 方案1 | PA66 50 wt% + GF 30 wt% + ADP 10 wt%，较 Run-02 降低 ADP | 理由 |",
        "### 方案 1\n| 方案1 | PA66 50 wt% + GF 30 wt% + ADP 10 wt% 为避免起霜 | 理由 |",
        "### 方案 1\n- PA66 50 wt% + GF 30 wt% + ADP 10 wt% (avoid blooming)",
        "### 方案 1\n| 方案1 | PA66 50 wt% + GF 30 wt% + ADP 10 wt% | 红线 |",
        "### 方案 1\n| 组分 | 用量 |\n| --- | --- |\n| Run-A | 50 wt% PA66 |\n| Run-B | 30 wt% GF |\n| Run-C | 10 wt% ADP |",
    )
    for text in invalid_repros:
        warnings = audit_proposal_guardrails(text, snapshot)
        assert any(
            w.code == "formulation_wt_sum_violation" and "90" in w.message
            for w in warnings
        ), f"Expected 90 wt% violation for:\n{text}\nGot: {warnings}"

    # Pure redline warning sentences/rows MUST remain skipped.
    redline_skips = (
        "### 方案 1\n- 红线：Run-02 中 ADP 16 wt%、PA66 48.5 wt% 导致起霜，切勿重复",
        "### 方案 1\n- 避免使用 PA66 48.5 wt% + ADP 16 wt% 失败组合。",
        "### 方案 1\n| 避坑红线 | PA66 48.5 wt% + ADP 16 wt% | 禁用 |",
    )
    for text in redline_skips:
        assert not any(
            w.code == "formulation_wt_sum_violation"
            for w in audit_proposal_guardrails(text, snapshot)
        ), f"Unexpected wt_sum violation for redline:\n{text}"


def test_adversarial_audit_split_cell_phr_and_pe_wax() -> None:
    snapshot = _demo_snapshot()

    phr_repros = (
        "### 方案 1\n| 组分 | 用量 |\n| --- | --- |\n| PA66 | 120 phr |\n| ADP | 15 phr |",
        "### 方案 1\n| 方案1 | 120 phr | PA66 |",
    )
    for text in phr_repros:
        warnings = audit_proposal_guardrails(text, snapshot)
        assert any(
            w.code == "formulation_phr_matrix_violation" and "120" in w.message
            for w in warnings
        ), f"Expected 120 phr violation for:\n{text}\nGot: {warnings}"

    # PE wax is an additive, not the PE matrix.
    wax_ok = "### 方案 1\n- 15 phr PE wax + 100 phr PA66\n"
    assert not any(
        w.code == "formulation_phr_matrix_violation"
        for w in audit_proposal_guardrails(wax_ok, snapshot)
    )
    wax_bad = "### 方案 1\n- 15 phr PE wax + 120 phr PA66\n"
    assert any(
        w.code == "formulation_phr_matrix_violation" and "120" in w.message
        for w in audit_proposal_guardrails(wax_bad, snapshot)
    )


def test_adversarial_audit_bare_c_temp_repros() -> None:
    snapshot = _demo_snapshot()  # max_melt_temp_c = 300

    temp_repros = (
        "### 方案 1\n- PA66 305C 挤出",
        "### 方案 1\n- PA66 305C 熔体温度",
        "### 方案 1\n- GF 增强 PA66 305C",
        "### 方案 1\n- 305C glass transition",
        "### 方案 1\n- 305C fiber extrusion",
        "### 方案 1\n- 305C-zone4",
        "### 方案 1\n| 条件 | GF 305C 熔体温度 |",
    )
    for text in temp_repros:
        warnings = audit_proposal_guardrails(text, snapshot)
        assert any(
            w.code == "constraint_temp_exceeded" and "305 °C" in w.message
            for w in warnings
        ), f"Expected 305 °C violation for:\n{text}\nGot: {warnings}"

    grade_skips = (
        "### 方案 1\n- GF 305C grade",
        "### 方案 1\n- GF305C",
        "### 方案 1\n- PA66-305C",
        "### 方案 1\n- Zytel 70G33C",
        "### 方案 1\n- E-glass 305C 牌号",
        "### 方案 1\n- 305C grade",
    )
    for text in grade_skips:
        assert not any(
            w.code == "constraint_temp_exceeded"
            for w in audit_proposal_guardrails(text, snapshot)
        ), f"Unexpected temp violation for grade code:\n{text}"


def test_adversarial_audit_schema_nul_and_invisible_and_cli_scope_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad_query in ("\x00", "PA66\x00test", "\u200b", "\ufeff\u200b\u2060"):
        for model_cls in (
            LiteratureSearchRequest,
            RoutedQueryRequest,
            AnswerRequest,
            ConversationTurnPayload,
            ExperimentAdviseRequest,
        ):
            with pytest.raises(ValidationError):
                model_cls(query=bad_query)

    # _load_project_exp_doc_ids short-circuits on non-project scope_tag without touching DB.
    called = False

    def _fail_connect(*_a: Any, **_k: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("connect must not be called for non-project scope_tag")

    db_mod = types.ModuleType("polymer_kb.db")
    db_mod.connect = _fail_connect  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "polymer_kb.db", db_mod)

    assert cli_mod._load_project_exp_doc_ids("postgresql://unused", "public") == []
    assert cli_mod._load_project_exp_doc_ids("postgresql://unused", "alpha") == []
    assert cli_mod._load_project_exp_doc_ids("postgresql://unused", "") == []
    assert called is False
