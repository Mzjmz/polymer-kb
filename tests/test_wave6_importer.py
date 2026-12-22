"""Offline unit tests for Wave 6 Track 2B workbook parser and PostgreSQL importer."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from polymer_kb.experiments import importer as importer_mod
from polymer_kb.experiments.importer import (
    ImportResult,
    import_experiment_file,
    import_experiment_workbook,
    parse_experiment_workbook,
)
from polymer_kb.experiments.models import (
    ExperimentRunInput,
    ExperimentWorkbook,
    FormulationComponentInput,
    OutcomeNoteInput,
    ProcessParamInput,
    ProjectSpecInput,
    TestResultInput,
    canonical_exp_grade,
    deterministic_exp_block_id,
    deterministic_exp_doc_id,
    deterministic_exp_grade_id,
    deterministic_project_id,
    deterministic_run_id,
    project_scope_tag,
    validate_workbook,
)
from polymer_kb.experiments.spreadsheet import (
    SHEET_FORMULATION,
    SHEET_HEADERS,
    SHEET_OUTCOMES,
    SHEET_PROCESS,
    SHEET_PROJECT,
    SHEET_RESULTS,
    SHEET_RUNS,
    SHEET_TARGETS,
    write_experiment_template_xlsx,
    write_xlsx_sheets,
)


@dataclass
class _RecordedStatement:
    sql: str
    params: dict[str, Any]


class _FakeCursor:
    def __init__(self, row: tuple[Any, ...] | None = None) -> None:
        self._row = row

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._row


class _RecordingConn:
    """Offline recording fake DB connection matching psycopg3's `conn.execute(...)`."""

    def __init__(self, *, known_grades: dict[str, str] | None = None, known_runs: set[str] | None = None) -> None:
        self.statements: list[_RecordedStatement] = []
        self.known_grades = dict(known_grades or {})
        self.known_runs = set(known_runs or set())

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> _FakeCursor:
        bound = dict(params or {})
        self.statements.append(_RecordedStatement(sql=" ".join(sql.split()), params=bound))
        norm_sql = " ".join(sql.lower().split())
        if norm_sql.startswith("select grade_id from material_grades"):
            ref = bound.get("ref")
            grade_id = self.known_grades.get(ref) if isinstance(ref, str) else None
            return _FakeCursor((grade_id,) if grade_id is not None else None)
        if norm_sql.startswith("select run_id from experiment_runs"):
            parent_run_id = bound.get("parent_run_id")
            if isinstance(parent_run_id, str) and parent_run_id in self.known_runs:
                return _FakeCursor((parent_run_id,))
            return _FakeCursor(None)
        return _FakeCursor(None)

    def inserts_into(self, table: str) -> list[_RecordedStatement]:
        prefix = f"INSERT INTO {table} "
        return [stmt for stmt in self.statements if stmt.sql.startswith(prefix)]

    def deletes_from(self, table: str) -> list[_RecordedStatement]:
        prefix = f"DELETE FROM {table} "
        return [stmt for stmt in self.statements if stmt.sql.startswith(prefix)]


def _assert_pg_property_checks(stmt: _RecordedStatement) -> None:
    """Mirror sql/001_init_schema.sql chk_mp_state_trust_matrix & chk_mp_searchable_value_valid."""

    assert "'raw_fact', 'auto_approved', NULL, TRUE" in stmt.sql
    params = stmt.params
    assert params["value_role"] in ("typical", "nominal", "min", "max")

    rel = params["value_relation"]
    lo = params["si_lower"]
    hi = params["si_upper"]
    lo_inc = params["si_lower_inclusive"]
    hi_inc = params["si_upper_inclusive"]
    approx = params["is_approximate"]
    enum_val = params["enum_value_std"]

    if rel == "enum":
        assert enum_val is not None
        assert lo is None and hi is None
    elif rel == "exact":
        assert lo is not None and hi == lo and lo_inc and hi_inc
    elif rel == "range_closed":
        assert lo is not None and hi is not None and lo <= hi and lo_inc and hi_inc
    elif rel == "gt":
        assert lo is not None and not lo_inc and hi is None
    elif rel == "gte":
        assert lo is not None and lo_inc and hi is None
    elif rel == "lt":
        assert lo is None and hi is not None and not hi_inc
    elif rel == "lte":
        assert lo is None and hi is not None and hi_inc
    elif rel == "approx":
        assert lo is not None and hi == lo and approx
    else:
        raise AssertionError(f"unsupported value_relation: {rel!r}")


def test_parse_demo_template_is_100pct_valid(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "demo.xlsx"
    write_experiment_template_xlsx(xlsx_path, include_sample=True)

    workbook = parse_experiment_workbook(xlsx_path)
    report = validate_workbook(workbook)

    assert report.valid is True, f"unexpected validation errors: {report.issues}"
    assert [i for i in report.issues if i.severity == "error"] == []
    assert workbook.project.project_code == "pa66_fr_demo"
    assert workbook.project.polymer_family == "PA66"
    assert workbook.project.constraints == {"max_melt_temp_c": 300, "halogen_free": True}
    assert len(workbook.project.target_spec) == 4
    assert len(workbook.runs) == 3

    for run in workbook.runs:
        total_wt = sum(c.amount_value for c in run.formulation)
        assert math.isclose(total_wt, 100.0, abs_tol=1e-9)
        assert all(c.amount_unit == "wt%" for c in run.formulation)
        assert len(run.test_results) == 4
        assert len(run.outcomes) == 1

    # Changed variables split cleanly on semicolons.
    run02 = next(r for r in workbook.runs if r.run_code == "Run-02")
    assert run02.parent_run_code == "Run-01"
    assert run02.changed_variables == ["fr_wt_pct: 12->16", "base_resin_wt_pct: 57.5->53.5"]


def test_parse_extra_constraints_changed_vars_and_errors(tmp_path: Path) -> None:
    # 1. Extra constraint fields + multiple changed_variables delimiters + JSON list
    json_path = tmp_path / "custom.json"
    json_path.write_text(
        json.dumps(
            {
                SHEET_PROJECT: [
                    {"field": "project_code", "value": "PC-FR-01"},
                    {"field": "title", "value": "PC Flame Retardant"},
                    {"field": "polymer_family", "value": "PC"},
                    {"field": "constraints_json", "value": '{"halogen_free": true}'},
                    {"field": "max_melt_temp_c", "value": "315"},
                    {"field": "min_gloss", "value": "85.5"},
                    {"field": "note_tag", "value": "automotive"},
                ],
                SHEET_TARGETS: [],
                SHEET_RUNS: [
                    {
                        "run_code": "R1",
                        "overall_status": "passed",
                        "changed_variables": "fr:0->5, compat:0->1；temp:280->285|screw:300->320",
                    },
                    {
                        "run_code": "R2",
                        "parent_run_code": "R1",
                        "overall_status": "completed",
                        "changed_variables": '["a", "b"]',
                    },
                ],
                SHEET_FORMULATION: [],
                SHEET_PROCESS: [],
                SHEET_RESULTS: [],
                SHEET_OUTCOMES: [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    wb = parse_experiment_workbook(json_path)
    assert wb.project.constraints == {
        "halogen_free": True,
        "max_melt_temp_c": 315,
        "min_gloss": 85.5,
        "note_tag": "automotive",
    }
    assert wb.runs[0].changed_variables == ["fr:0->5", "compat:0->1", "temp:280->285", "screw:300->320"]
    assert wb.runs[1].changed_variables == ["a", "b"]

    # 2. Missing required project fields
    missing_proj = tmp_path / "missing_proj.json"
    missing_proj.write_text(
        json.dumps({SHEET_PROJECT: [{"field": "project_code", "value": "p1"}]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="missing required field"):
        parse_experiment_workbook(missing_proj)

    # 3. Unknown run_code in child sheet
    bad_child = tmp_path / "bad_child.json"
    bad_child.write_text(
        json.dumps(
            {
                SHEET_PROJECT: [
                    {"field": "project_code", "value": "pc_test"},
                    {"field": "title", "value": "Test"},
                    {"field": "polymer_family", "value": "PC"},
                ],
                SHEET_RUNS: [{"run_code": "R1"}],
                SHEET_FORMULATION: [
                    {
                        "run_code": "R99",
                        "component_role": "matrix",
                        "material_name": "PC",
                        "amount_value": "100",
                        "amount_unit": "wt%",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unknown run_code 'R99'"):
        parse_experiment_workbook(bad_child)


def test_dry_run_skips_db_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    xlsx_path = tmp_path / "demo.xlsx"
    write_experiment_template_xlsx(xlsx_path, include_sample=True)

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("connect() must not be called during dry_run")

    monkeypatch.setattr(importer_mod, "connect", _boom)

    result = import_experiment_file(xlsx_path, dry_run=True)
    assert isinstance(result, ImportResult)
    assert result.valid is True
    assert result.dry_run is True
    assert result.project_code == "pa66_fr_demo"
    assert result.project_id == deterministic_project_id("pa66_fr_demo")
    assert result.scope_tag == "project:pa66_fr_demo"
    assert result.runs_imported == 0
    assert result.properties_imported == 0
    assert result.outcomes_imported == 0
    assert result.outbox_enqueued == 0


def test_invalid_workbook_returns_invalid_without_touching_db(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("connect() must not be called for invalid workbook")

    monkeypatch.setattr(importer_mod, "connect", _boom)

    bad_wb = ExperimentWorkbook(
        project=ProjectSpecInput(
            project_code="pa66_bad_sum",
            title="Bad Sum Project",
            polymer_family="PA66",
        ),
        runs=[
            ExperimentRunInput(
                run_code="R01",
                formulation=[
                    FormulationComponentInput(
                        component_role="matrix",
                        material_name="PA66",
                        amount_value=80.0,
                        amount_unit="wt%",
                    ),
                    FormulationComponentInput(
                        component_role="filler",
                        material_name="GF",
                        amount_value=30.0,
                        amount_unit="wt%",
                    ),
                ],
                test_results=[
                    TestResultInput(
                        property_name_std="notched_impact_kj_m2",
                        raw_value_str="12",
                        raw_unit="J/m",
                    )
                ],
            )
        ],
    )

    result = import_experiment_workbook(bad_wb)
    assert result.valid is False
    assert result.runs_imported == 0
    errors = [issue for issue in result.validation.issues if issue.severity == "error"]
    assert any("110" in issue.message for issue in errors)
    assert any("J/m" in issue.message for issue in errors)

    # Also handle invalid project_code cleanly without raising or opening DB.
    bad_code_wb = ExperimentWorkbook(
        project=ProjectSpecInput(
            project_code="bad/code",
            title="Invalid Code",
            polymer_family="PA66",
        )
    )
    bad_code_result = import_experiment_workbook(bad_code_wb)
    assert bad_code_result.valid is False
    assert bad_code_result.project_id == ""
    assert bad_code_result.scope_tag == ""


def test_sql_execution_toposort_all_tables_and_idempotency(tmp_path: Path) -> None:
    # Build an xlsx where child runs appear BEFORE their parent Run-01 in the Runs sheet.
    xlsx_path = tmp_path / "reversed_lineage.xlsx"
    write_xlsx_sheets(
        xlsx_path,
        {
            SHEET_PROJECT: [
                list(SHEET_HEADERS[SHEET_PROJECT]),
                ["project_code", "pa66_fr_demo", ""],
                ["title", "PA66 FR Demo", ""],
                ["polymer_family", "PA66", ""],
                ["status", "active", ""],
                ["constraints_json", '{"max_melt_temp_c": 300}', ""],
            ],
            SHEET_TARGETS: [
                list(SHEET_HEADERS[SHEET_TARGETS]),
                ["tensile_strength", ">=", 135, "", "MPa", "", "dry", "must", ""],
                ["ul94_rating", "==", "", "", "", "V-0", "unspecified", "must", ""],
            ],
            SHEET_RUNS: [
                list(SHEET_HEADERS[SHEET_RUNS]),
                ["Run-03", "Run-02", "2026-03-08", "Chen", "partial", "Step 3", "toughener:0->5"],
                ["Run-02", "Run-01", "2026-03-04", "Li", "failed", "Step 2", "fr:12->16"],
                ["Run-01", "", "2026-03-01", "Li", "partial", "Baseline", "baseline"],
            ],
            SHEET_FORMULATION: [
                list(SHEET_HEADERS[SHEET_FORMULATION]),
                ["Run-01", "matrix", "PA66 Neat", 70.0, "wt%", "PA66-RV27", "L1", ""],
                ["Run-01", "filler", "GF", 30.0, "wt%", "GF-30", "G1", ""],
                ["Run-02", "matrix", "PA66 Neat", 54.0, "wt%", "PA66-RV27", "L1", ""],
                ["Run-02", "filler", "GF", 30.0, "wt%", "", "G1", ""],
                ["Run-02", "flame_retardant", "ADP", 16.0, "wt%", "", "F1", ""],
                ["Run-03", "matrix", "PA66 Neat", 49.0, "wt%", "PA66-RV27", "L1", ""],
                ["Run-03", "filler", "GF", 30.0, "wt%", "", "G1", ""],
                ["Run-03", "flame_retardant", "ADP", 16.0, "wt%", "", "F1", ""],
                ["Run-03", "toughener", "POE-g-MAH", 5.0, "wt%", "", "T1", ""],
            ],
            SHEET_PROCESS: [
                list(SHEET_HEADERS[SHEET_PROCESS]),
                ["Run-01", "compounding", "melt_temp", "285 C", 285, "C", "Die Temp"],
                ["Run-02", "compounding", "melt_temp", "282 C", 282, "C", "Die Temp"],
                ["Run-03", "injection", "mold_temp", "95 C", 95, "C", "Mold Temp"],
            ],
            SHEET_RESULTS: [
                list(SHEET_HEADERS[SHEET_RESULTS]),
                ["Run-01", "tensile_strength", "152", "MPa", "dry", "ISO 527-2", "1A", 23, 50, "", 4.0, "typical"],
                ["Run-01", "ul94_rating", "v-1", "", "unspecified", "UL 94", "", 23, 50, "", 1.6, "nominal"],
                ["Run-02", "tensile_strength", "120-124", "MPa", "dry", "ISO 527-2", "", 23, 50, "", 4.0, "typical"],
                ["Run-02", "tensile_modulus", "> 8.5", "GPa", "dry", "ISO 527-2", "", 23, 50, "", 4.0, "min"],
                ["Run-03", "tensile_strength", "~133", "MPa", "dry", "ISO 527-2", "", 23, 50, "", 4.0, "typical"],
                ["Run-03", "hdt", "<= 240", "C", "dry", "ISO 75-2", "", "", "", 1.8, 4.0, "max"],
            ],
            SHEET_OUTCOMES: [
                list(SHEET_HEADERS[SHEET_OUTCOMES]),
                ["Run-02", "failure_mode", "blocker", "brittle_fracture", "Brittle fracture at 16 wt% ADP."],
                ["Run-03", "observation", "info", "", "Impact recovered."],
            ],
        },
    )

    conn1 = _RecordingConn(known_grades={"PA66-RV27": "grd_ref_pa66"})
    res1 = import_experiment_file(xlsx_path, conn=conn1, enqueue_outbox=True)

    assert res1.valid is True
    assert res1.dry_run is False
    assert res1.project_code == "pa66_fr_demo"
    assert res1.project_id == deterministic_project_id("pa66_fr_demo")
    assert res1.scope_tag == project_scope_tag("pa66_fr_demo")
    assert res1.runs_imported == 3
    assert res1.properties_imported == 6
    assert res1.outcomes_imported == 2
    assert res1.outbox_enqueued == 5  # 3 summary blocks + 2 outcome blocks

    # Topological order: Run-01 -> Run-02 -> Run-03
    run_inserts = conn1.inserts_into("experiment_runs")
    assert [s.params["run_code"] for s in run_inserts] == ["Run-01", "Run-02", "Run-03"]
    assert run_inserts[0].params["parent_run_id"] is None
    assert run_inserts[1].params["parent_run_id"] == deterministic_run_id("pa66_fr_demo", "Run-01")
    assert run_inserts[2].params["parent_run_id"] == deterministic_run_id("pa66_fr_demo", "Run-02")

    # Every required table written.
    for table in (
        "research_projects",
        "raw_documents",
        "material_grades",
        "parsed_blocks",
        "material_properties",
        "experiment_runs",
        "formulation_components",
        "process_parameters",
        "experiment_outcomes",
        "milvus_sync_outbox",
    ):
        assert conn1.inserts_into(table), f"expected INSERT into {table}"

    # raw_documents & material_grades contracts
    doc_inserts = conn1.inserts_into("raw_documents")
    assert all(s.params["doc_type"] == "LAB_EXPERIMENT" for s in doc_inserts) if "doc_type" in doc_inserts[0].params else all("'LAB_EXPERIMENT'" in s.sql for s in doc_inserts)
    assert all(s.params["scope_tag"] == "project:pa66_fr_demo" for s in doc_inserts)
    assert len({s.params["sha256"] for s in doc_inserts}) == 3

    grade_inserts = conn1.inserts_into("material_grades")
    assert [s.params["canonical_grade"] for s in grade_inserts] == [
        canonical_exp_grade("pa66_fr_demo", "Run-01"),
        canonical_exp_grade("pa66_fr_demo", "Run-02"),
        canonical_exp_grade("pa66_fr_demo", "Run-03"),
    ]
    assert grade_inserts[0].params["grade_id"] == deterministic_exp_grade_id("pa66_fr_demo", "Run-01")

    # grade_ref_id resolved for known grade and None for unknown grade.
    fc_inserts = conn1.inserts_into("formulation_components")
    pa66_rows = [s for s in fc_inserts if s.params["material_name"] == "PA66 Neat"]
    assert all(s.params["grade_ref_id"] == "grd_ref_pa66" for s in pa66_rows)
    gf_rows = [s for s in fc_inserts if s.params["material_name"] == "GF"]
    assert all(s.params["grade_ref_id"] is None for s in gf_rows)

    # material_properties CHECK matrix validation (exact, enum, range_closed, gt, approx, lte).
    prop_inserts = conn1.inserts_into("material_properties")
    assert len(prop_inserts) == 6
    by_rel = {s.params["value_relation"]: s.params for s in prop_inserts}
    assert set(by_rel) == {"exact", "enum", "range_closed", "gt", "approx", "lte"}
    for stmt in prop_inserts:
        _assert_pg_property_checks(stmt)
    assert by_rel["enum"]["enum_value_std"] == "V-1"
    assert by_rel["gt"]["si_lower"] == pytest.approx(8500.0)
    assert by_rel["gt"]["si_unit"] == "MPa"
    assert by_rel["exact"]["test_standard_family"] == "ISO 527"
    assert by_rel["exact"]["specimen_code"] == "1A"
    assert by_rel["enum"]["test_standard_family"] == "UL 94"

    # Outbox rows reference summary + outcome blocks.
    outbox_inserts = conn1.inserts_into("milvus_sync_outbox")
    expected_chunks = {
        deterministic_exp_block_id(deterministic_exp_doc_id("pa66_fr_demo", "Run-01"), "summary"),
        deterministic_exp_block_id(deterministic_exp_doc_id("pa66_fr_demo", "Run-02"), "summary"),
        deterministic_exp_block_id(deterministic_exp_doc_id("pa66_fr_demo", "Run-02"), "outcome_1"),
        deterministic_exp_block_id(deterministic_exp_doc_id("pa66_fr_demo", "Run-03"), "summary"),
        deterministic_exp_block_id(deterministic_exp_doc_id("pa66_fr_demo", "Run-03"), "outcome_1"),
    }
    assert {s.params["chunk_id"] for s in outbox_inserts} == expected_chunks
    assert all("'parsed_chunk'" in s.sql and "'UPSERT'" in s.sql and "'pending'" in s.sql for s in outbox_inserts)

    # Outcome blocks linked properly to experiment_outcomes.
    outcome_inserts = conn1.inserts_into("experiment_outcomes")
    assert outcome_inserts[0].params["block_id"] == deterministic_exp_block_id(
        deterministic_exp_doc_id("pa66_fr_demo", "Run-02"), "outcome_1"
    )

    # Summary block contains rich searchable text.
    block_inserts = conn1.inserts_into("parsed_blocks")
    run02_summary = next(
        s.params["content_text"]
        for s in block_inserts
        if s.params["block_id"] == deterministic_exp_block_id(deterministic_exp_doc_id("pa66_fr_demo", "Run-02"), "summary")
    )
    assert "[Project pa66_fr_demo | Run-02 | status=failed" in run02_summary
    assert "Brittle fracture at 16 wt% ADP." in run02_summary
    assert "ADP" in run02_summary

    # Re-import is idempotent: exact same deterministic IDs and child DELETEs executed.
    conn2 = _RecordingConn(known_grades={"PA66-RV27": "grd_ref_pa66"})
    res2 = import_experiment_file(xlsx_path, conn=conn2, enqueue_outbox=True)
    assert res2 == res1
    assert [s.params["run_id"] for s in conn2.inserts_into("experiment_runs")] == [
        s.params["run_id"] for s in run_inserts
    ]
    assert [s.params["prop_id"] for s in conn2.inserts_into("material_properties")] == [
        s.params["prop_id"] for s in prop_inserts
    ]
    assert [s.params["sha256"] for s in conn2.inserts_into("raw_documents")] == [
        s.params["sha256"] for s in doc_inserts
    ]
    assert len(conn2.deletes_from("formulation_components")) == 3
    assert len(conn2.deletes_from("process_parameters")) == 3
    assert len(conn2.deletes_from("experiment_outcomes")) == 3
    assert len(conn2.deletes_from("material_properties")) == 3
    assert len(conn2.deletes_from("parsed_blocks")) == 3


def test_enqueue_outbox_false_and_salted_sha256_across_projects() -> None:
    shared_run = ExperimentRunInput(
        run_code="Run-01",
        overall_status="passed",
        formulation=[
            FormulationComponentInput(
                component_role="matrix",
                material_name="PA66",
                amount_value=100.0,
                amount_unit="wt%",
            )
        ],
        process_params=[
            ProcessParamInput(stage="drying", param_name_std="temp", raw_value_str="80 C", si_value=80.0, si_unit="degC")
        ],
        outcomes=[OutcomeNoteInput(summary_text="Clean baseline.")],
    )
    wb_a = ExperimentWorkbook(
        project=ProjectSpecInput(project_code="proj_alpha", title="Alpha", polymer_family="PA66"),
        runs=[shared_run],
    )
    wb_b = ExperimentWorkbook(
        project=ProjectSpecInput(project_code="proj_beta", title="Beta", polymer_family="PA66"),
        runs=[shared_run],
    )

    conn_a = _RecordingConn()
    conn_b = _RecordingConn()
    res_a = import_experiment_workbook(wb_a, conn=conn_a, enqueue_outbox=False)
    res_b = import_experiment_workbook(wb_b, conn=conn_b, enqueue_outbox=False)

    assert res_a.valid is True and res_a.outbox_enqueued == 0
    assert res_b.valid is True and res_b.outbox_enqueued == 0
    assert conn_a.inserts_into("milvus_sync_outbox") == []
    assert conn_b.inserts_into("milvus_sync_outbox") == []

    sha_a = conn_a.inserts_into("raw_documents")[0].params["sha256"]
    sha_b = conn_b.inserts_into("raw_documents")[0].params["sha256"]
    assert sha_a != sha_b
