"""Wave 7B Track 1 (W7B-01): Academic mean ± sd support tests.

All tests are offline (no DB, no network, no LLM). Default behavior MUST remain
strictly PRD v2.5 compliant (plus_minus_unsupported).
"""

from __future__ import annotations

from pathlib import Path
from typing import Self

import pytest

from polymer_kb.domain.intervals import (
    NormalizedInterval,
    interval_satisfies,
    parse_value_expression,
)
from polymer_kb.domain.properties import normalize_property_value
from polymer_kb.ingestion.block_builder import ParsedBlockDraft
from polymer_kb.ingestion.conflicts import (
    PropertyRowSnapshot,
    _require_check,
    _snapshot_from_draft,
    row_can_be_approved,
    searchable_value_valid,
)
from polymer_kb.ingestion.extractor import (
    BlockExtractionResult,
    ExtractedPropertyCandidate,
)
from polymer_kb.ingestion.grade_resolver import DocumentGradeContext, GradeStore
from polymer_kb.ingestion.pipeline import _parser
from polymer_kb.ingestion.table_grid import parse_table_html
from polymer_kb.ingestion.verifier import (
    _value_in_cell,
    verify_block_extraction,
    verify_extracted_candidate,
)
from polymer_kb.query.models import MultiPropertyFilterQuery, PropertyPredicate
from polymer_kb.query.sql_builder import build_multi_property_query
from polymer_kb.sync.property_card import format_si_bounds, render_property_card_line

ROOT = Path(__file__).resolve().parents[1]
SQL_001 = ROOT / "sql" / "001_init_schema.sql"
SQL_004 = ROOT / "sql" / "004_support_plus_minus_values.sql"


def _make_table_block(html: str, doc_id: str = "paper-7b") -> ParsedBlockDraft:
    grid = parse_table_html(html)
    return ParsedBlockDraft(
        doc_id=doc_id,
        parser_run_id="run-7b",
        block_type="table",
        page_no=2,
        block_id=f"blk-{doc_id}-t1",
        content_hash="hash-7b",
        table_grid_json=grid,
    )


class TestDefaultBackwardCompatibility:
    @pytest.mark.parametrize(
        "raw",
        ["185 ± 5", r"$13.7 \pm 0.5$", "185 +/- 5", "185 + / - 5"],
    )
    def test_parse_default_stays_unsupported(self, raw: str) -> None:
        parsed = parse_value_expression(raw)
        assert parsed.value_relation == "plus_minus_unsupported"
        assert parsed.raw_lower is None
        assert parsed.raw_upper is None
        assert parsed.mean_raw is None
        assert parsed.sd_raw is None

    def test_normalize_default_stays_unsupported(self) -> None:
        res = normalize_property_value("tensile_strength", "195 ± 5", "MPa")
        assert not res.ok
        assert res.value_relation == "plus_minus_unsupported"
        assert res.si_lower is None
        assert res.si_upper is None
        assert res.si_mean is None
        assert res.si_sd is None


class TestParsePlusMinusEnabled:
    @pytest.mark.parametrize(
        ("raw", "mean", "sd", "low", "high"),
        [
            ("195 ± 5", 195.0, 5.0, 190.0, 200.0),
            ("195±5", 195.0, 5.0, 190.0, 200.0),
            (r"$13.7 \pm 0.5$", 13.7, 0.5, 13.2, 14.2),
            (r"13.7 \pm 0.5", 13.7, 0.5, 13.2, 14.2),
            ("185 +/- 5", 185.0, 5.0, 180.0, 190.0),
            ("195 + / - 5", 195.0, 5.0, 190.0, 200.0),
            ("-20 ± 2", -20.0, 2.0, -22.0, -18.0),
            ("100 ± 0", 100.0, 0.0, 100.0, 100.0),
        ],
    )
    def test_valid_plus_minus_forms(
        self, raw: str, mean: float, sd: float, low: float, high: float
    ) -> None:
        parsed = parse_value_expression(raw, allow_plus_minus=True)
        assert parsed.value_relation == "plus_minus"
        assert parsed.lower_inc is True
        assert parsed.upper_inc is True
        assert parsed.is_approximate is False
        assert parsed.mean_raw == pytest.approx(mean)
        assert parsed.sd_raw == pytest.approx(sd)
        assert parsed.raw_lower == pytest.approx(low)
        assert parsed.raw_upper == pytest.approx(high)

    @pytest.mark.parametrize(
        "raw",
        [
            "10 ± 2 ± 1",
            "10 ± -2",
            "± 5",
            "10 ±",
            "abc ± 2",
            "10 ± xyz",
            "10 ± inf",
            "nan ± 1",
        ],
    )
    def test_malformed_plus_minus_rejected(self, raw: str) -> None:
        parsed = parse_value_expression(raw, allow_plus_minus=True)
        assert parsed.value_relation == "plus_minus_unsupported"
        assert parsed.raw_lower is None
        assert parsed.raw_upper is None


class TestNormalizePlusMinus:
    def test_fahrenheit_affine_conversion_scales_sd_without_offset(self) -> None:
        res = normalize_property_value(
            "glass_transition_temp",
            "-20 ± 2",
            "°F",
            allow_plus_minus=True,
        )
        assert res.ok
        assert res.value_relation == "plus_minus"
        assert res.si_unit == "degC"
        expected_low = (-22.0 - 32.0) * 5.0 / 9.0
        expected_high = (-18.0 - 32.0) * 5.0 / 9.0
        expected_mean = (-20.0 - 32.0) * 5.0 / 9.0
        expected_sd = 2.0 * 5.0 / 9.0
        assert res.si_lower == pytest.approx(expected_low)
        assert res.si_upper == pytest.approx(expected_high)
        assert res.si_mean == pytest.approx(expected_mean)
        assert res.si_sd == pytest.approx(expected_sd)
        assert res.si_lower_inclusive is True
        assert res.si_upper_inclusive is True

    def test_kelvin_affine_conversion_scales_sd_without_offset(self) -> None:
        res = normalize_property_value(
            "melting_temp",
            "500 ± 5",
            "K",
            allow_plus_minus=True,
        )
        assert res.ok
        assert res.si_mean == pytest.approx(500.0 - 273.15)
        assert res.si_sd == pytest.approx(5.0)
        assert res.si_lower == pytest.approx(495.0 - 273.15)
        assert res.si_upper == pytest.approx(505.0 - 273.15)

    def test_zero_sd_sets_equal_bounds(self) -> None:
        res = normalize_property_value(
            "tensile_strength",
            "100 ± 0",
            "MPa",
            allow_plus_minus=True,
        )
        assert res.ok
        assert res.value_relation == "plus_minus"
        assert res.si_lower == res.si_upper == 100.0
        assert res.si_mean == 100.0
        assert res.si_sd == 0.0

    def test_physical_bounds_still_reject_out_of_range(self) -> None:
        res = normalize_property_value(
            "tensile_strength",
            "5 ± 10",
            "MPa",
            allow_plus_minus=True,
        )
        assert not res.ok
        assert res.failure_code == "out_of_physical_bounds"
        assert res.value_relation == "plus_minus"
        assert res.si_lower == pytest.approx(-5.0)
        assert res.si_upper == pytest.approx(15.0)


class TestVerifierPlusMinusSafetyGuard:
    def _paper_and_tds_fixture(self) -> tuple[ParsedBlockDraft, ExtractedPropertyCandidate]:
        html = (
            "<table>"
            "<thead><tr><th>Grade</th><th>Tensile Strength (MPa)</th></tr></thead>"
            "<tbody><tr><td>Zytel 70G33L</td><td>195 ± 5</td></tr></tbody>"
            "</table>"
        )
        block = _make_table_block(html)
        candidate = ExtractedPropertyCandidate(
            property_name_std="tensile_strength",
            property_name_raw="Tensile Strength",
            raw_value_str="195 ± 5",
            raw_unit="MPa",
            grade_raw="Zytel 70G33L",
            source_row_idx=1,
            source_col_idx=1,
            evidence_page=2,
            condition_extra_json={"specimen_note": "ASTM bar"},
        )
        return block, candidate

    def test_paper_row_auto_approved_with_stat_provenance(self) -> None:
        block, candidate = self._paper_and_tds_fixture()
        store = GradeStore()
        store.register_grade(canonical_grade="Zytel 70G33L", polymer_family="PA66")
        ctx = DocumentGradeContext(
            polymer_family="PA66",
            is_single_grade_table=False,
            allow_sample_codes=True,
            doc_id="paper-7b",
        )
        draft = verify_extracted_candidate(
            candidate,
            block,
            ctx,
            store,
            allow_paper_plus_minus=True,
            doc_type="PAPER",
        )
        assert draft.review_status == "auto_approved"
        assert draft.value_relation == "plus_minus"
        assert draft.si_lower == pytest.approx(190.0)
        assert draft.si_upper == pytest.approx(200.0)
        assert draft.si_lower_inclusive is True
        assert draft.si_upper_inclusive is True
        assert draft.condition_extra_json["specimen_note"] == "ASTM bar"
        assert draft.condition_extra_json["stat_mean_si"] == pytest.approx(195.0)
        assert draft.condition_extra_json["stat_sd_si"] == pytest.approx(5.0)
        assert draft.condition_extra_json["stat_unit"] == "MPa"
        assert draft.condition_extra_json["stat_basis"] == "mean_plus_minus_sd"
        assert draft.verifier_report_json["checks"]["allow_paper_plus_minus"] is True

    def test_tds_row_still_deferred_even_when_flag_enabled(self) -> None:
        block, candidate = self._paper_and_tds_fixture()
        store = GradeStore()
        store.register_grade(canonical_grade="Zytel 70G33L", polymer_family="PA66")
        ctx = DocumentGradeContext(
            polymer_family="PA66",
            is_single_grade_table=False,
            allow_sample_codes=False,
            doc_id="tds-7b",
        )
        draft = verify_extracted_candidate(
            candidate,
            block,
            ctx,
            store,
            allow_paper_plus_minus=True,
            doc_type="TDS",
        )
        assert draft.review_status == "pending_review"
        assert draft.value_relation == "plus_minus_unsupported"
        assert draft.si_lower is None
        assert draft.si_upper is None
        assert draft.reason_codes == ["plus_minus_unsupported"]
        assert "stat_mean_si" not in draft.condition_extra_json
        assert draft.verifier_report_json["checks"]["allow_paper_plus_minus"] is False

    def test_verify_block_extraction_threads_plus_minus_and_preserves_default(self) -> None:
        block, candidate = self._paper_and_tds_fixture()
        store = GradeStore()
        store.register_grade(canonical_grade="Zytel 70G33L", polymer_family="PA66")
        ctx = DocumentGradeContext(
            polymer_family="PA66",
            is_single_grade_table=False,
            allow_sample_codes=True,
            doc_id="paper-7b",
        )
        extraction = BlockExtractionResult(
            block_id=block.block_id,
            content_hash=block.content_hash,
            candidates=[candidate],
        )
        default_drafts = verify_block_extraction(extraction, block, ctx, store)
        assert default_drafts[0].review_status == "pending_review"
        assert default_drafts[0].value_relation == "plus_minus_unsupported"

        enabled_drafts = verify_block_extraction(
            extraction,
            block,
            ctx,
            store,
            allow_paper_plus_minus=True,
            doc_type="PAPER",
        )
        assert enabled_drafts[0].review_status == "auto_approved"
        assert enabled_drafts[0].value_relation == "plus_minus"

    def test_pipeline_cli_flag_defaults_false(self) -> None:
        parser = _parser()
        default_args = parser.parse_args(["ingest", "sample.pdf"])
        assert default_args.allow_paper_plus_minus is False
        enabled_args = parser.parse_args(["ingest", "sample.pdf", "--allow-paper-plus-minus"])
        assert enabled_args.allow_paper_plus_minus is True


class TestSqlAndIntervalAndPropertyCard:
    def test_sql_004_constraints_and_sql_001_untouched(self) -> None:
        sql_004 = SQL_004.read_text(encoding="utf-8")
        assert "chk_mp_value_relation" in sql_004
        assert "chk_mp_searchable_value_valid" in sql_004
        assert "'plus_minus'" in sql_004
        assert "'plus_minus_unsupported'" in sql_004
        assert "value_relation = 'plus_minus'" in sql_004
        assert "si_lower <= si_upper" in sql_004
        assert "si_lower_inclusive" in sql_004
        assert "si_upper_inclusive" in sql_004
        assert "DROP VIEW" not in sql_004.upper()
        assert "CREATE OR REPLACE VIEW" not in sql_004.upper()
        assert "DROP CONSTRAINT IF EXISTS chk_mp_state_trust_matrix" not in sql_004
        assert "ADD CONSTRAINT chk_mp_state_trust_matrix" not in sql_004

        sql_001 = SQL_001.read_text(encoding="utf-8")
        assert "'plus_minus'" not in sql_001
        assert "value_relation NOT IN (\n                'plus_minus_unsupported', 'bounded_open_unsupported'" in sql_001

    def test_interval_semantics_and_sql_builder_treat_plus_minus_as_closed_interval(self) -> None:
        iv = NormalizedInterval(
            lower=190.0,
            lower_inc=True,
            upper=200.0,
            upper_inc=True,
            value_relation="plus_minus",
        )
        assert interval_satisfies(iv, "gte", value_si=185.0, policy="strict_guaranteed") is True
        assert interval_satisfies(iv, "gte", value_si=195.0, policy="strict_guaranteed") is False
        assert interval_satisfies(iv, "gte", value_si=195.0, policy="overlap_candidate") is True
        assert interval_satisfies(iv, "eq", value_si=195.0, policy="strict_guaranteed") is False

        query = MultiPropertyFilterQuery(
            caller_scope_filter="public",
            predicates=[
                PropertyPredicate(
                    property_name_std="tensile_strength",
                    comparator="gte",
                    value_si=185.0,
                    range_match_policy="strict_guaranteed",
                )
            ],
        )
        built = build_multi_property_query(query)
        assert "plus_minus" not in built.sql
        assert "v.si_lower >=" in built.sql

    def test_property_card_renders_plus_minus_cleanly(self) -> None:
        row = {
            "property_name_std": "tensile_strength",
            "raw_value_str": "195 ± 5",
            "raw_unit": "MPa",
            "value_relation": "plus_minus",
            "si_lower": 190.0,
            "si_upper": 200.0,
            "si_unit": "MPa",
            "value_role": "typical",
            "test_standard_raw": "ISO 527",
            "test_standard_family": "ISO_527",
            "specimen_code": None,
            "condition_state": "dry",
            "condition_temp_c": 23.0,
            "condition_humidity_pct": None,
            "condition_load_mpa": None,
            "condition_thickness_mm": None,
            "condition_frequency_hz": None,
            "evidence_page": 2,
            "trust_level": "model_extracted",
            "review_status": "auto_approved",
        }
        assert format_si_bounds(row) == "[190, 200]"
        line = render_property_card_line(row)
        assert "tensile_strength: 195 ± 5 MPa (SI: [190, 200] MPa)" in line
        assert "role=typical" in line


class TestConflictsAndCellMatchingPlusMinus:
    def test_searchable_value_valid_plus_minus(self) -> None:
        base = {
            "value_relation": "plus_minus",
            "si_lower": 190.0,
            "si_upper": 200.0,
            "si_lower_inclusive": True,
            "si_upper_inclusive": True,
            "is_approximate": False,
            "enum_value_std": None,
        }
        assert searchable_value_valid(base) is True
        assert searchable_value_valid({**base, "si_lower": 195.0, "si_upper": 195.0}) is True
        assert searchable_value_valid({**base, "si_lower": 201.0, "si_upper": 200.0}) is False
        assert searchable_value_valid({**base, "si_lower": None}) is False
        assert searchable_value_valid({**base, "si_upper": None}) is False
        assert searchable_value_valid({**base, "si_lower_inclusive": False}) is False
        assert searchable_value_valid({**base, "si_upper_inclusive": False}) is False

    def test_row_can_be_approved_and_require_check_accept_plus_minus(self) -> None:
        html = (
            "<table>"
            "<thead><tr><th>Grade</th><th>Tensile Strength (MPa)</th></tr></thead>"
            "<tbody><tr><td>Zytel 70G33L</td><td>195 ± 5</td></tr></tbody>"
            "</table>"
        )
        block = _make_table_block(html)
        candidate = ExtractedPropertyCandidate(
            property_name_std="tensile_strength",
            property_name_raw="Tensile Strength",
            raw_value_str="195 ± 5",
            raw_unit="MPa",
            grade_raw="Zytel 70G33L",
            source_row_idx=1,
            source_col_idx=1,
            evidence_page=2,
        )
        store = GradeStore()
        store.register_grade(canonical_grade="Zytel 70G33L", polymer_family="PA66")
        ctx = DocumentGradeContext(
            polymer_family="PA66",
            is_single_grade_table=False,
            allow_sample_codes=True,
            doc_id="paper-7b",
        )
        draft = verify_extracted_candidate(
            candidate,
            block,
            ctx,
            store,
            allow_paper_plus_minus=True,
            doc_type="PAPER",
        )
        assert draft.review_status == "auto_approved"
        assert draft.value_relation == "plus_minus"
        snapshot = _snapshot_from_draft(draft)
        assert isinstance(snapshot, PropertyRowSnapshot)
        assert row_can_be_approved(snapshot) is True
        _require_check(snapshot)

    def test_persist_verified_properties_admits_plus_minus_without_demotion(self) -> None:
        from polymer_kb.ingestion.conflicts import _auto_candidate, persist_verified_properties

        class _FakeCursor:
            def __init__(self, rows: list[dict] | None = None) -> None:
                self._rows = rows or []

            def __enter__(self) -> Self:
                return self

            def __exit__(self, *_args: object) -> bool:
                return False

            def execute(self, _sql: str, _params: object = None) -> None:
                return None

            def fetchall(self) -> list[dict]:
                return list(self._rows)

            def fetchone(self) -> tuple[int]:
                return (1,)

        class _FakeConn:
            def __init__(self) -> None:
                self.inserted_params: list[dict] = []

            def cursor(self, **_kwargs: object) -> _FakeCursor:
                return _FakeCursor([])

            def execute(self, sql: str, params: object = None) -> _FakeCursor:
                if "INSERT INTO material_properties" in sql and isinstance(params, dict):
                    self.inserted_params.append(dict(params))
                return _FakeCursor()

        html = (
            "<table>"
            "<thead><tr><th>Grade</th><th>Tensile Strength (MPa)</th></tr></thead>"
            "<tbody><tr><td>Zytel 70G33L</td><td>195 ± 5</td></tr></tbody>"
            "</table>"
        )
        block = _make_table_block(html)
        candidate = ExtractedPropertyCandidate(
            property_name_std="tensile_strength",
            property_name_raw="Tensile Strength",
            raw_value_str="195 ± 5",
            raw_unit="MPa",
            grade_raw="Zytel 70G33L",
            source_row_idx=1,
            source_col_idx=1,
            evidence_page=2,
        )
        store = GradeStore()
        store.register_grade(canonical_grade="Zytel 70G33L", polymer_family="PA66")
        ctx = DocumentGradeContext(
            polymer_family="PA66",
            is_single_grade_table=False,
            allow_sample_codes=True,
            doc_id="paper-7b",
        )
        draft = verify_extracted_candidate(
            candidate,
            block,
            ctx,
            store,
            allow_paper_plus_minus=True,
            doc_type="PAPER",
        )
        assert _auto_candidate(draft, _snapshot_from_draft(draft)) is True
        conn = _FakeConn()
        snapshots = persist_verified_properties(conn, [draft])  # type: ignore[arg-type]
        assert len(snapshots) == 1
        assert snapshots[0].review_status == "auto_approved"
        assert snapshots[0].value_relation == "plus_minus"
        assert conn.inserted_params[0]["review_status"] == "auto_approved"

    def test_value_in_cell_normalizes_plus_minus_variants(self) -> None:
        assert _value_in_cell("195 ± 5", "195±5") is True
        assert _value_in_cell("195 +/- 5", "195 ± 5") is True
        assert _value_in_cell("195 + / - 5", r"$195 \pm 5$") is True
        assert _value_in_cell("195", "195 ± 5") is False
