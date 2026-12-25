"""Offline tests for Wave 6 SQL migration 003 and L5 experiment models."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from polymer_kb.domain.families import POLYMER_FAMILIES
from polymer_kb.experiments import (
    AMOUNT_UNITS,
    COMPONENT_ROLES,
    FAILURE_CATEGORIES,
    OUTCOME_SEVERITIES,
    OUTCOME_TYPES,
    PROCESS_STAGES,
    RUN_STATUSES,
    TARGET_OPS,
    ExperimentAdviseResult,
    ExperimentRunInput,
    ExperimentWorkbook,
    ExternalLiteratureRef,
    FormulationComponentInput,
    OutcomeNoteInput,
    ProcessParamInput,
    ProjectAnalysisSnapshot,
    ProjectSpecInput,
    ProposalGuardrailWarning,
    RedlineItem,
    RunDelta,
    RunPropertySummary,
    RunSummary,
    TargetGapItem,
    TargetSpecItem,
    TestResultInput,
    canonical_exp_grade,
    deterministic_exp_block_id,
    deterministic_exp_doc_id,
    deterministic_exp_grade_id,
    deterministic_exp_prop_id,
    deterministic_project_id,
    deterministic_run_id,
    normalize_project_code,
    project_scope_tag,
    validate_workbook,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SQL_003 = REPO_ROOT / "sql" / "003_project_experiment_schema.sql"
SQL_001 = REPO_ROOT / "sql" / "001_init_schema.sql"


def _base_project(**overrides: object) -> ProjectSpecInput:
    payload: dict[str, object] = {
        "project_code": "PA66-FR-2026",
        "title": "Halogen-free FR PA66",
        "polymer_family": "PA66",
        "target_spec": [
            TargetSpecItem(
                property_name_std="tensile_strength",
                op=">=",
                target_value=140.0,
                unit="MPa",
                priority="must",
            ),
            TargetSpecItem(
                property_name_std="ul94_rating",
                op="==",
                enum_value="V-0",
                priority="must",
            ),
        ],
    }
    payload.update(overrides)
    return ProjectSpecInput(**payload)


def _wt_formulation(matrix: float = 70.0, filler: float = 30.0) -> list[FormulationComponentInput]:
    return [
        FormulationComponentInput(
            component_role="matrix",
            material_name="PA66 resin",
            amount_value=matrix,
            amount_unit="wt%",
        ),
        FormulationComponentInput(
            component_role="filler",
            material_name="Glass fiber",
            amount_value=filler,
            amount_unit="wt%",
        ),
    ]


class TestDeterministicIdsAndScope:
    def test_normalize_project_code(self) -> None:
        assert normalize_project_code("  PA66 FR  2026 ") == "pa66_fr_2026"
        assert normalize_project_code("pc-fr_v2") == "pc-fr_v2"

    @pytest.mark.parametrize("bad", ["", "a", "-bad", "_bad", "bad/code", "x" * 49, "proj:1"])
    def test_normalize_project_code_rejects_invalid(self, bad: str) -> None:
        with pytest.raises(ValueError):
            normalize_project_code(bad)

    def test_project_scope_tag_and_length_bound(self) -> None:
        tag = project_scope_tag("A" + "b1" * 23 + "c")
        assert tag.startswith("project:")
        assert len(tag) == 56
        assert len(tag) < 64

    def test_canonical_grade_and_deterministic_ids(self) -> None:
        code = "PA66-FR-2026"
        run = "R01"
        assert canonical_exp_grade(code, f" {run} ") == "EXP:pa66-fr-2026:R01"

        pid1 = deterministic_project_id(code)
        pid2 = deterministic_project_id("pa66-fr-2026")
        assert pid1 == pid2
        assert re.fullmatch(r"prj_[0-9a-f]{12}", pid1)

        rid = deterministic_run_id(code, run)
        assert rid == deterministic_run_id("pa66-fr-2026", " R01 ")
        assert re.fullmatch(r"run_[0-9a-f]{12}", rid)

        gid = deterministic_exp_grade_id(code, run)
        assert gid == deterministic_exp_grade_id("pa66-fr-2026", run)
        assert re.fullmatch(r"grd_exp_[0-9a-f]{12}", gid)

        did = deterministic_exp_doc_id(code, run)
        assert did == deterministic_exp_doc_id("pa66-fr-2026", run)
        assert re.fullmatch(r"doc_exp_[0-9a-f]{12}", did)

        short_blk = deterministic_exp_block_id(did, "outcome_1")
        assert short_blk == f"{did}_outcome_1"
        assert len(short_blk) <= 110

        long_blk = deterministic_exp_block_id(did, "note_" + "x" * 200)
        assert len(long_blk) <= 110
        assert long_blk == deterministic_exp_block_id(did, "note_" + "x" * 200)

        prop_id = deterministic_exp_prop_id(rid, "tensile_strength:dry")
        assert prop_id == deterministic_exp_prop_id(rid, "tensile_strength:dry")
        assert re.fullmatch(r"prp_exp_[0-9a-f]{12}", prop_id)

        # Different runs stay isolated.
        assert deterministic_exp_grade_id(code, "R01") != deterministic_exp_grade_id(code, "R02")
        assert deterministic_exp_doc_id(code, "R01") != deterministic_exp_doc_id(code, "R02")


class TestWorkbookValidation:
    def test_valid_wt_percent_and_si_and_ul94(self) -> None:
        wb = ExperimentWorkbook(
            project=_base_project(),
            runs=[
                ExperimentRunInput(
                    run_code="R01",
                    run_date="2026-10-01",
                    overall_status="passed",
                    formulation=_wt_formulation(70.0, 30.0),
                    process_params=[
                        ProcessParamInput(
                            stage="compounding",
                            param_name_std="barrel_temp",
                            raw_value_str="280 °C",
                            si_value=280.0,
                            si_unit="degC",
                        )
                    ],
                    test_results=[
                        TestResultInput(
                            property_name_std="tensile_strength",
                            raw_value_str="155",
                            raw_unit="MPa",
                            condition_state="dry",
                            test_standard_raw="ISO 527-2",
                        ),
                        TestResultInput(
                            property_name_std="tensile_modulus",
                            raw_value_str="9.5",
                            raw_unit="GPa",
                        ),
                        TestResultInput(
                            property_name_std="ul94_rating",
                            raw_value_str="v0",
                        ),
                    ],
                    outcomes=[
                        OutcomeNoteInput(
                            outcome_type="observation",
                            severity="info",
                            summary_text="Smooth extrusion and uniform pellets.",
                        )
                    ],
                )
            ],
        )
        report = validate_workbook(wb)
        assert report.valid is True
        assert report.issues == []

    def test_bad_wt_percent_sum_errors(self) -> None:
        wb = ExperimentWorkbook(
            project=_base_project(),
            runs=[
                ExperimentRunInput(
                    run_code="R01",
                    formulation=_wt_formulation(75.0, 30.0),
                )
            ],
        )
        report = validate_workbook(wb)
        assert report.valid is False
        assert any(
            i.severity == "error" and i.field == "formulation" and "105" in i.message
            for i in report.issues
        )

    def test_valid_phr_matrix_plus_additives(self) -> None:
        wb = ExperimentWorkbook(
            project=_base_project(polymer_family="EPOXY"),
            runs=[
                ExperimentRunInput(
                    run_code="E01",
                    formulation=[
                        FormulationComponentInput(
                            component_role="matrix",
                            material_name="DGEBA epoxy",
                            amount_value=100.0,
                            amount_unit="phr",
                        ),
                        FormulationComponentInput(
                            component_role="curing_agent",
                            material_name="DDM",
                            amount_value=27.0,
                            amount_unit="phr",
                        ),
                    ],
                )
            ],
        )
        report = validate_workbook(wb)
        assert report.valid is True
        assert report.issues == []

    def test_bad_phr_matrix_sum_errors(self) -> None:
        wb = ExperimentWorkbook(
            project=_base_project(polymer_family="EPOXY"),
            runs=[
                ExperimentRunInput(
                    run_code="E01",
                    formulation=[
                        FormulationComponentInput(
                            component_role="matrix",
                            material_name="DGEBA epoxy",
                            amount_value=80.0,
                            amount_unit="phr",
                        ),
                        FormulationComponentInput(
                            component_role="curing_agent",
                            material_name="DDM",
                            amount_value=20.0,
                            amount_unit="phr",
                        ),
                    ],
                )
            ],
        )
        report = validate_workbook(wb)
        assert report.valid is False
        assert any(
            i.severity == "error" and i.field == "formulation" and "80" in i.message
            for i in report.issues
        )

    def test_phr_without_matrix_emits_warning_only(self) -> None:
        wb = ExperimentWorkbook(
            project=_base_project(polymer_family="EPOXY"),
            runs=[
                ExperimentRunInput(
                    run_code="E01",
                    formulation=[
                        FormulationComponentInput(
                            component_role="other",
                            material_name="Base resin",
                            amount_value=100.0,
                            amount_unit="phr",
                        ),
                    ],
                )
            ],
        )
        report = validate_workbook(wb)
        assert report.valid is True
        assert any(i.severity == "warning" and i.field == "formulation" for i in report.issues)

    def test_duplicate_run_code_and_cycles_and_external_parent(self) -> None:
        wb = ExperimentWorkbook(
            project=_base_project(),
            runs=[
                ExperimentRunInput(run_code="R01", parent_run_code="R02"),
                ExperimentRunInput(run_code="R02", parent_run_code="R01"),
                ExperimentRunInput(run_code="R03", parent_run_code="R03"),
                ExperimentRunInput(run_code="R03", parent_run_code="EXT_00"),
            ],
        )
        report = validate_workbook(wb)
        assert report.valid is False
        assert any("duplicate run_code" in i.message for i in report.issues)
        assert any("cannot be its own parent" in i.message for i in report.issues)
        assert any("cycle" in i.message for i in report.issues)
        assert any(
            i.severity == "warning" and "EXT_00" in i.message
            for i in report.issues
        )

    def test_invalid_unit_unknown_property_and_bad_enum(self) -> None:
        wb = ExperimentWorkbook(
            project=_base_project(),
            runs=[
                ExperimentRunInput(
                    run_code="R01",
                    test_results=[
                        TestResultInput(
                            property_name_std="notched_impact_kj_m2",
                            raw_value_str="12",
                            raw_unit="J/m",
                        ),
                        TestResultInput(
                            property_name_std="imaginary_prop",
                            raw_value_str="10",
                            raw_unit="MPa",
                        ),
                        TestResultInput(
                            property_name_std="ul94_rating",
                            raw_value_str="V-9",
                        ),
                    ],
                )
            ],
        )
        report = validate_workbook(wb)
        assert report.valid is False
        errors = [i for i in report.issues if i.severity == "error"]
        assert len(errors) == 3

    def test_invalid_polymer_family_and_negative_amount(self) -> None:
        wb = ExperimentWorkbook(
            project=_base_project(polymer_family="UNOBTANIUM"),
            runs=[
                ExperimentRunInput(
                    run_code="R01",
                    formulation=[
                        FormulationComponentInput(
                            component_role="matrix",
                            material_name="PA66",
                            amount_value=-5.0,
                            amount_unit="wt%",
                        )
                    ],
                )
            ],
        )
        report = validate_workbook(wb)
        assert report.valid is False
        assert any(i.field == "project.polymer_family" for i in report.issues)
        assert any("amount_value" in i.field for i in report.issues)

    def test_shared_analytics_and_advise_models_roundtrip(self) -> None:
        snapshot = ProjectAnalysisSnapshot(
            project_id=deterministic_project_id("pa66-fr-2026"),
            project_code="pa66-fr-2026",
            scope_tag=project_scope_tag("pa66-fr-2026"),
            title="Halogen-free FR PA66",
            polymer_family="PA66",
            status="active",
            run_count=1,
            runs=[
                RunSummary(
                    run_id=deterministic_run_id("pa66-fr-2026", "R01"),
                    run_code="R01",
                    overall_status="passed",
                    properties=[
                        RunPropertySummary(
                            prop_id="prp_exp_000000000001",
                            property_name_std="tensile_strength",
                            raw_value_str="150",
                            raw_unit="MPa",
                            si_lower=150.0,
                            si_upper=150.0,
                            si_unit="MPa",
                        )
                    ],
                )
            ],
            target_gaps=[
                TargetGapItem(
                    property_name_std="tensile_strength",
                    op=">=",
                    target_display=">= 140 MPa",
                    met=True,
                )
            ],
            lineage_deltas=[
                RunDelta(parent_run_code="R00", child_run_code="R01", child_status="passed")
            ],
            redlines=[
                RedlineItem(
                    run_code="R00",
                    severity="blocker",
                    failure_category="blooming_migration",
                    summary_text="Surface blooming after aging.",
                )
            ],
        )
        result = ExperimentAdviseResult(
            project_code="pa66-fr-2026",
            query="How to improve impact?",
            proposal_text="Test 3 wt% compatibilizer.",
            snapshot=snapshot,
            literature_refs=[
                ExternalLiteratureRef(doc_id="doc_1", block_id="blk_1", page_no=2)
            ],
            guardrail_warnings=[
                ProposalGuardrailWarning(code="LOW_FR", message="Watch UL94 V-0 margin.")
            ],
        )
        assert result.mode == "D"
        assert result.model_dump()["snapshot"]["project_code"] == "pa66-fr-2026"


class TestSql003Migration:
    def test_sql_003_structure_and_invariants(self) -> None:
        sql = SQL_003.read_text(encoding="utf-8")
        sql_001 = SQL_001.read_text(encoding="utf-8")

        # Safe scope_tag widening and exact ordinary view recreation.
        assert "DROP VIEW IF EXISTS v_searchable_properties;" in sql
        assert "ALTER TABLE raw_documents ALTER COLUMN scope_tag TYPE VARCHAR(64);" in sql
        view_match_001 = re.search(
            r"CREATE OR REPLACE VIEW v_searchable_properties AS\s+.*?;",
            sql_001,
            flags=re.DOTALL,
        )
        view_match_003 = re.search(
            r"CREATE OR REPLACE VIEW v_searchable_properties AS\s+.*?;",
            sql,
            flags=re.DOTALL,
        )
        assert view_match_001 is not None
        assert view_match_003 is not None
        assert " ".join(view_match_003.group(0).split()) == " ".join(
            view_match_001.group(0).split()
        )
        assert "MATERIALIZED VIEW" not in sql.upper()

        # Ordering: DROP VIEW before ALTER COLUMN before CREATE OR REPLACE VIEW.
        idx_drop = sql.index("DROP VIEW IF EXISTS v_searchable_properties;")
        idx_alter = sql.index("ALTER TABLE raw_documents ALTER COLUMN scope_tag TYPE VARCHAR(64);")
        idx_create_view = sql.index("CREATE OR REPLACE VIEW v_searchable_properties AS")
        assert idx_drop < idx_alter < idx_create_view

        # Extended doc_type values.
        assert "'TDS'" in sql
        assert "'PAPER'" in sql
        assert "'PATENT'" in sql
        assert "'LAB_EXPERIMENT'" in sql
        assert "'PROJECT_REPORT'" in sql

        # All 5 L5 tables exist with IF NOT EXISTS.
        for table in (
            "research_projects",
            "experiment_runs",
            "formulation_components",
            "process_parameters",
            "experiment_outcomes",
        ):
            assert f"CREATE TABLE IF NOT EXISTS {table} (" in sql

        # Exact 17 polymer families match POLYMER_FAMILIES.
        fam_match = re.search(
            r"CONSTRAINT chk_rp_polymer_family CHECK\s*\(\s*polymer_family IN\s*\((.*?)\)\s*\)",
            sql,
            flags=re.DOTALL,
        )
        assert fam_match is not None
        sql_families = set(re.findall(r"'([^']+)'", fam_match.group(1)))
        assert len(sql_families) == 17
        assert sql_families.issubset(set(POLYMER_FAMILIES))
        assert len(POLYMER_FAMILIES) == 34

        # CHECK value sets align with Python constants.
        for val in COMPONENT_ROLES:
            assert f"'{val}'" in sql
        for val in AMOUNT_UNITS:
            assert f"'{val}'" in sql
        for val in PROCESS_STAGES:
            assert f"'{val}'" in sql
        for val in RUN_STATUSES:
            assert f"'{val}'" in sql
        for val in OUTCOME_TYPES:
            assert f"'{val}'" in sql
        for val in OUTCOME_SEVERITIES:
            assert f"'{val}'" in sql
        for val in FAILURE_CATEGORIES:
            assert f"'{val}'" in sql
        assert TARGET_OPS == (">=", "<=", ">", "<", "==", "range")

        # Required indexes.
        for idx_name in (
            "idx_eruns_project",
            "idx_eruns_parent",
            "idx_eruns_doc",
            "idx_fc_run",
            "idx_pp_run",
            "idx_eo_run",
            "idx_eo_severity",
        ):
            assert f"CREATE INDEX IF NOT EXISTS {idx_name}" in sql

        # Basic balanced parentheses check.
        assert sql.count("(") == sql.count(")")
