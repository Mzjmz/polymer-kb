"""Wave 18 Slice 1 (W18-01): science hard gates, 32-class non-grade headers, EU comma & unit norm."""

from __future__ import annotations

from typing import Any

import pytest

from polymer_kb.domain.intervals import InvalidIntervalError, parse_value_expression
from polymer_kb.domain.properties import (
    PROPERTY_VOCABULARY,
    UnsupportedUnitError,
    normalize_property_value,
)
from polymer_kb.ingestion.block_builder import ParsedBlockDraft
from polymer_kb.ingestion.extractor import ExtractedPropertyCandidate
from polymer_kb.ingestion.grade_resolver import (
    DocumentGradeContext,
    GradeStore,
    _is_non_grade_header,
    resolve_or_create_grade_id,
)
from polymer_kb.ingestion.verifier import verify_extracted_candidate

_PRIMARY_GRADE = "Zytel 70G33L"
_PRIMARY_ID = "grade_primary"


def _cell(
    text: str,
    *,
    row_headers: list[str] | None = None,
    col_headers: list[str] | None = None,
    markers: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "text": text,
        "row_headers": list(row_headers or []),
        "col_headers": list(col_headers or []),
        "footnote_markers": list(markers or []),
    }


def _table_block(
    *,
    prop_label: str,
    value_text: str,
    header: str = "Value",
    unit: str = "",
    method: str | None = None,
    doc_id: str = "doc-w18",
) -> ParsedBlockDraft:
    if method is not None:
        rows = [
            [_cell("Property"), _cell("Test Method"), _cell(header), _cell("Unit")],
            [
                _cell(prop_label),
                _cell(method, row_headers=[prop_label], col_headers=["Test Method"]),
                _cell(value_text, row_headers=[prop_label], col_headers=[header]),
                _cell(unit, row_headers=[prop_label], col_headers=["Unit"]),
            ],
        ]
    else:
        rows = [
            [_cell("Property"), _cell(header), _cell("Unit")],
            [
                _cell(prop_label),
                _cell(value_text, row_headers=[prop_label], col_headers=[header]),
                _cell(unit, row_headers=[prop_label], col_headers=["Unit"]),
            ],
        ]
    return ParsedBlockDraft(
        doc_id=doc_id,
        parser_run_id="run-w18",
        block_type="table",
        page_no=1,
        block_id="blk-w18",
        content_hash="hash-w18",
        table_grid_json={
            "has_valid_header": True,
            "header_row_count": 1,
            "num_rows": len(rows),
            "num_cols": len(rows[0]),
            "cells": rows,
            "footnote_map": {},
        },
        content_text=None,
        safe_deferral=False,
    )


def _ctx(
    family: str = "PA66",
    *,
    primary: str = _PRIMARY_GRADE,
    primary_id: str = _PRIMARY_ID,
    single: bool = True,
    allow_sample_codes: bool = False,
) -> DocumentGradeContext:
    return DocumentGradeContext(
        primary_grade_id=primary_id,
        primary_canonical_grade=primary,
        is_single_grade_table=single,
        polymer_family=family,
        doc_id="doc-w18",
        allow_sample_codes=allow_sample_codes,
    )


def _verify_table_row(
    *,
    family: str,
    prop_std: str,
    prop_label: str,
    raw_value: str,
    raw_unit: str | None,
    test_standard_raw: str | None = None,
    header: str = "Value",
    method_cell: str | None = None,
    cell_text: str | None = None,
    evidence_quote: str | None = None,
    grade_raw: str | None = None,
    ground_standard: bool = False,
) -> Any:
    shown_value = raw_value if cell_text is None else cell_text
    effective_method = method_cell if method_cell is not None else (test_standard_raw if ground_standard else None)
    block = _table_block(
        prop_label=prop_label,
        value_text=shown_value,
        header=header,
        unit=raw_unit or "",
        method=effective_method,
    )
    col_idx = 2 if effective_method is not None else 1
    cand = ExtractedPropertyCandidate(
        property_name_std=prop_std,
        property_name_raw=prop_label,
        grade_raw=grade_raw,
        raw_value_str=raw_value,
        raw_unit=raw_unit,
        test_standard_raw=test_standard_raw,
        source_row_idx=1,
        source_col_idx=col_idx,
        evidence_page=1,
        evidence_quote=evidence_quote,
    )
    store = GradeStore()
    store.register_grade(
        grade_id=_PRIMARY_ID,
        canonical_grade=_PRIMARY_GRADE,
        polymer_family=family,
    )
    return verify_extracted_candidate(cand, block, _ctx(family=family), store)


# ---------------------------------------------------------------------------
# 1. Vocabulary count strictly locked at 26
# ---------------------------------------------------------------------------


def test_property_vocabulary_count_locked_at_26() -> None:
    assert len(PROPERTY_VOCABULARY) == 26


# ---------------------------------------------------------------------------
# 2. European decimal comma & thousands separator safety (intervals.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "relation", "lower", "upper"),
    [
        ("0,90", "exact", 0.90, 0.90),
        (">0,90", "gt", 0.90, None),
        ("1,13", "exact", 1.13, 1.13),
        ("0,905", "exact", 0.905, 0.905),
        ("-0,90", "exact", -0.90, -0.90),
        ("0,90 - 0,95", "range_closed", 0.90, 0.95),
        ("1,2×10^5", "exact", 1.2e5, 1.2e5),
    ],
)
def test_eu_decimal_comma_supported(
    raw: str,
    relation: str,
    lower: float | None,
    upper: float | None,
) -> None:
    parsed = parse_value_expression(raw)
    assert parsed.value_relation == relation
    assert parsed.raw_lower == pytest.approx(lower) if lower is not None else parsed.raw_lower is None
    assert parsed.raw_upper == pytest.approx(upper) if upper is not None else parsed.raw_upper is None


@pytest.mark.parametrize("raw", ["1,000", "12,500", "1,234", "1,000,000"])
def test_thousands_commas_not_treated_as_decimals(raw: str) -> None:
    with pytest.raises(InvalidIntervalError):
        parse_value_expression(raw)


# ---------------------------------------------------------------------------
# 3. Spaced slash units & duplicate trailing unit normalization (properties.py)
# ---------------------------------------------------------------------------


def test_density_spaced_unit_eu_comma_and_duplicate_trailing_unit() -> None:
    roechling = normalize_property_value("density", ">0,90", "g / cm^3")
    assert roechling.ok is True
    assert roechling.value_relation == "gt"
    assert roechling.si_lower == pytest.approx(0.90)
    assert roechling.si_upper is None
    assert roechling.si_unit == "g/cm3"

    hostacom = normalize_property_value("density", "1.13 g/cm3", "g/cm3")
    assert hostacom.ok is True
    assert hostacom.value_relation == "exact"
    assert hostacom.si_lower == pytest.approx(1.13)
    assert hostacom.si_upper == pytest.approx(1.13)
    assert hostacom.si_unit == "g/cm3"
    assert hostacom.raw_value_str == "1.13 g/cm3"

    spaced_dup = normalize_property_value("density", "1.13 g / cm^3", "g/cm³")
    assert spaced_dup.ok is True
    assert spaced_dup.si_lower == pytest.approx(1.13)

    impact_spaced = normalize_property_value("notched_impact_kj_m2", "10", "kJ / m^2")
    assert impact_spaced.ok is True
    assert impact_spaced.si_lower == pytest.approx(10.0)

    mfr_dup = normalize_property_value("melt_flow_rate", "12 g/10 min", "g/10min")
    assert mfr_dup.ok is True
    assert mfr_dup.si_lower == pytest.approx(12.0)

    temp_dup = normalize_property_value("melting_temp", "260 °C", "degC")
    assert temp_dup.ok is True
    assert temp_dup.si_lower == pytest.approx(260.0)


def test_mismatched_or_missing_trailing_unit_still_rejected() -> None:
    with pytest.raises(InvalidIntervalError):
        normalize_property_value("density", "1.13 kg/m3", "g/cm3")
    with pytest.raises(InvalidIntervalError):
        normalize_property_value("density", "1.13 g/cm3", None)
    with pytest.raises(InvalidIntervalError):
        normalize_property_value("volume_resistivity", "1e10 Mohm*cm", "mohm*cm")
    with pytest.raises(UnsupportedUnitError):
        normalize_property_value("density", "1.13", "lb/ft3")
    # Dimensionless placeholders must never be stripped by _strip_matching_trailing_unit.
    from polymer_kb.domain.properties import _strip_matching_trailing_unit

    assert _strip_matching_trailing_unit("3.5 1", "1", "dielectric_constant") is None
    assert _strip_matching_trailing_unit("3.5 -", "-", "dielectric_constant") is None
    assert (
        _strip_matching_trailing_unit("3.5 dimensionless", "dimensionless", "dielectric_constant")
        is None
    )
    assert _strip_matching_trailing_unit("0.02 1", "1", "dissipation_factor") is None
    assert _strip_matching_trailing_unit("0.02 -", "-", "dissipation_factor") is None
    with pytest.raises(InvalidIntervalError):
        normalize_property_value("dielectric_constant", "3.5 -", "-")
    with pytest.raises(InvalidIntervalError):
        normalize_property_value("dielectric_constant", "3.5 dimensionless", "dimensionless")
    with pytest.raises(InvalidIntervalError):
        normalize_property_value("dissipation_factor", "0.02 -", "-")


# ---------------------------------------------------------------------------
# 4. 32-class non-grade garbage header interception (grade_resolver.py)
# ---------------------------------------------------------------------------


_GARBAGE_HEADERS = [
    # Leading punctuation
    ") VALUES2",
    ") VALUES3",
    ".2 ( .5) .4 (6.0) 86 12 41",
    "$ ^{-6}/K$ 10",
    r"$T_{m}/^{\circ}C$",
    "(unclosed",
    ",comma",
    "/slash",
    "*star",
    "=eq",
    "+plus",
    # VALUES tokens
    "VALUES",
    "VALUES2",
    "VALUES3",
    "1) VALUES",
    "TYPICAL VALUES",
    "NOMINAL VALUES",
    # LaTeX math
    r"foo \circ C",
    "alpha^{-6}",
    # Scientific notation (plain & spaced)
    "5. 0E-3",
    "6. 4E-3",
    "7. 0E-005",
    "1.0E14",
    # Pure ratio/pct without polymer matrix
    "20/30/40 wt%",
    "15 wt%",
    "20/30%",
    # Property/method/condition row-header leaks
    "HDT/Af",
    "HDT/Bf",
    "HDT, 1.8 MPa",
    "Heat deflection temp",
    "Charpy notched",
    "Izod impact",
    "Vicat softening",
    "Mold shrinkage",
    "Relative permittivity ( ) 100HZ",
    "Dielectric constant",
    "Dissipation factor",
    "Water absorption",
    "Moisture absorption",
    "Volume resistivity",
    "Surface resistivity",
    "Thermal conductivity",
    "Tensile modulus",
    "Tensile strength",
    "Flexural modulus",
    "Flexural strength",
    "Melt flow rate",
    "Melt volume rate",
    "sim. to ISO 527",
    "similar to ISO 179",
    "Unnotched Charpy",
    "V-notch Izod",
    "edgew 80*10*4",
    "flatw 80*10*4",
    "unannealed",
    "sp=4",
    # Frequency / duration / RH suffixes
    "GHz (3) 10",
    "Sustamid 1MHZ",
    "Sample 100HZ",
    "Sample 1KHZ",
    "Soaked 24HRS",
    "Conditioned 50 RH",
    # Standalone FR suffix without grade digits
    "Ultrason S HB",
    "Ultrason S V-2",
    "HB",
    "V-0",
    # Unbalanced / empty parentheses
    "Grade (A",
    "Grade ( )",
]


@pytest.mark.parametrize("garbage", _GARBAGE_HEADERS)
def test_non_grade_garbage_headers_blocked(garbage: str) -> None:
    assert _is_non_grade_header(garbage) is True
    tds_ctx = DocumentGradeContext(polymer_family="MULTI", allow_sample_codes=False)
    store = GradeStore()
    res = resolve_or_create_grade_id(garbage, tds_ctx, store)
    assert res.resolved is False
    assert res.grade_id is None
    assert store.export_rows()["material_grades"] == []


def test_garbage_primary_or_cell_header_never_creates_junk_grade() -> None:
    # Garbage primary_canonical_grade must never register a junk row.
    bad_ctx = _ctx(primary=") VALUES2", primary_id="grade_bad", single=True)
    bad_store = GradeStore()
    bad_res = resolve_or_create_grade_id(None, bad_ctx, bad_store)
    assert bad_res.resolved is False
    assert bad_res.grade_id is None
    assert bad_store.export_rows()["material_grades"] == []

    # Valid single-grade TDS table falls back to primary_canonical_grade when col header is garbage.
    draft = _verify_table_row(
        family="PA66",
        prop_std="density",
        prop_label="Density",
        raw_value="1.14",
        raw_unit="g/cm3",
        header=") VALUES2",
    )
    assert draft.grade_id == _PRIMARY_ID
    assert draft.canonical_grade == _PRIMARY_GRADE
    assert draft.review_status == "auto_approved"

    # primary_canonical_grade omitted, only primary_grade_id pointing to a garbage record.
    id_only_store = GradeStore()
    id_only_store.register_grade(
        grade_id="grade_junk",
        canonical_grade=") VALUES2",
        polymer_family="PA66",
    )
    id_only_ctx = DocumentGradeContext(
        primary_grade_id="grade_junk",
        primary_canonical_grade=None,
        is_single_grade_table=True,
        polymer_family="PA66",
        doc_id="doc-w18",
    )
    id_only_res = resolve_or_create_grade_id(None, id_only_ctx, id_only_store)
    assert id_only_res.resolved is False
    assert id_only_res.grade_id is None

    # is_single_grade_table=True with candidate.grade_raw=") VALUES2" must NOT auto-approve or register junk.
    junk_cand_store = GradeStore()
    junk_cand_store.register_grade(
        grade_id=_PRIMARY_ID,
        canonical_grade=_PRIMARY_GRADE,
        polymer_family="PA66",
    )
    junk_cand_block = _table_block(
        prop_label="Density",
        value_text="1.14",
        header="Value",
        unit="g/cm3",
    )
    junk_cand = ExtractedPropertyCandidate(
        property_name_std="density",
        property_name_raw="Density",
        grade_raw=") VALUES2",
        raw_value_str="1.14",
        raw_unit="g/cm3",
        source_row_idx=1,
        source_col_idx=1,
        evidence_page=1,
    )
    junk_draft = verify_extracted_candidate(
        junk_cand,
        junk_cand_block,
        _ctx(family="PA66", single=True),
        junk_cand_store,
    )
    assert junk_draft.review_status == "pending_review"
    assert "grade_header_mismatch" in junk_draft.reason_codes
    assert junk_cand_store.find_by_canonical(") VALUES2") is None


_REAL_GRADES = [
    "Zytel 70G33L",
    "Makrolon 2805",
    "Makrolon 2405E",
    "ULTEM 2300",
    "Arnite AV2 360 S",
    "Pocan B1305",
    "Ultramid A3X2G5",
    "Ultramid B3S",
    "Ultradur B 4406 G6",
    "Amodel A-1133HS",
    "Kynar 1000 HD",
    "Rilsan BESNO MED",
    "Vespel SP-1",
    "SustaPEEK",
    "Moplen HP500N",
    "Bayblend FR3010",
    "Araldite LY 556",
    "Epon 828",
    "EP/10TEOPP",
    "PA66-GF30",
    "0-rPET/Am-CBAB",
    "Zytel 70G33HR",
    "Amodel A-1133 HR",
    "Makrolon 2405 HR",
    "Grilon TS 30 HR",
    "Zytel 70G33HRS",
    "A200RH",
]


@pytest.mark.parametrize("grade", _REAL_GRADES)
def test_real_grades_never_flagged_as_non_grade_header(grade: str) -> None:
    assert _is_non_grade_header(grade) is False
    ctx = DocumentGradeContext(polymer_family="MULTI", allow_sample_codes=False)
    res = resolve_or_create_grade_id(grade, ctx, GradeStore())
    if any(ch.isdigit() for ch in grade):
        assert res.resolved is True, grade
        assert res.grade_id is not None
    else:
        # Digitless commercial primary grades still bind cleanly as document primary.
        primary_ctx = _ctx(primary=grade, primary_id="grade_p", single=True)
        bound = resolve_or_create_grade_id(None, primary_ctx, GradeStore())
        assert bound.resolved is True
        assert bound.canonical_grade == grade


@pytest.mark.parametrize("formulation", ["PA66/20 wt% GF", "EP/10 wt% APP"])
def test_paper_composite_formulations_still_allowed(formulation: str) -> None:
    paper_ctx = DocumentGradeContext(
        polymer_family="PA66",
        allow_sample_codes=True,
        doc_id="paper-1",
    )
    assert _is_non_grade_header(formulation) is False
    res = resolve_or_create_grade_id(formulation, paper_ctx, GradeStore())
    assert res.resolved is True
    assert res.canonical_grade == formulation


# ---------------------------------------------------------------------------
# 5. Four deterministic science hard gates in verifier.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("prop_std", "prop_label", "raw_value", "raw_unit", "std", "method_cell"),
    [
        ("notched_impact_kj_m2", "Charpy impact", "80", "kJ/m2", "ISO 179/1eU", None),
        ("notched_impact_kj_m2", "Charpy impact", "80", "kJ/m2", "ISO 179-1eU", None),
        ("notched_impact_kj_m2", "Charpy impact", "80", "kJ/m2", "ISO 179-1/1 eU", None),
        ("notched_impact_kj_m2", "Izod impact", "60", "kJ/m2", "ISO 180/1U", None),
        ("notched_impact_kj_m2", "Izod impact", "60", "kJ/m2", "ISO 180-1U", None),
        ("notched_impact_kj_m2", "Izod impact", "60", "kJ/m2", "ISO 180/U", None),
        ("notched_impact_j_m", "Izod impact", "400", "J/m", "ASTM D4812", None),
        ("notched_impact_j_m", "Izod impact", "350", "J/m", "ASTM D256-E", None),
        ("notched_impact_kj_m2", "Charpy unnotched impact", "80", "kJ/m2", "ISO 179", None),
        ("notched_impact_j_m", "Un-notched Izod", "400", "J/m", "ASTM D256", None),
        ("notched_impact_kj_m2", "无缺口冲击强度", "70", "kJ/m2", "GB/T 1043", None),
        ("notched_impact_j_m", "Izod impact", "350", "J/m", "ASTM D256 Method E", None),
        ("notched_impact_kj_m2", "Charpy impact", "80", "kJ/m2", None, "ISO 179/1eU"),
    ],
)
def test_unnotched_impact_mismatch_blocked(
    prop_std: str,
    prop_label: str,
    raw_value: str,
    raw_unit: str,
    std: str | None,
    method_cell: str | None,
) -> None:
    draft = _verify_table_row(
        family="PA66",
        prop_std=prop_std,
        prop_label=prop_label,
        raw_value=raw_value,
        raw_unit=raw_unit,
        test_standard_raw=std,
        method_cell=method_cell,
    )
    assert "unnotched_impact_mismatch" in draft.reason_codes
    assert draft.is_safe_deferral is False
    assert draft.review_status == "pending_review"


def test_notched_impact_valid_cases_pass() -> None:
    charpy = _verify_table_row(
        family="PA66",
        prop_std="notched_impact_kj_m2",
        prop_label="Charpy notched impact",
        raw_value="12",
        raw_unit="kJ/m2",
        test_standard_raw="ISO 179/1eA",
        ground_standard=True,
    )
    assert charpy.review_status == "auto_approved"

    izod = _verify_table_row(
        family="PA66",
        prop_std="notched_impact_kj_m2",
        prop_label="Izod notched impact",
        raw_value="9",
        raw_unit="kJ/m2",
        test_standard_raw="ISO 180/1A",
        ground_standard=True,
    )
    assert izod.review_status == "auto_approved"

    astm = _verify_table_row(
        family="PA66",
        prop_std="notched_impact_j_m",
        prop_label="Izod impact, notched",
        raw_value="85",
        raw_unit="J/m",
        test_standard_raw="ASTM D256",
        ground_standard=True,
    )
    assert astm.review_status == "auto_approved"

    # Paragraph block isolation: sibling unnotched sentence must not poison notched quote.
    para = ParsedBlockDraft(
        doc_id="doc-w18",
        parser_run_id="run-w18",
        block_type="paragraph",
        page_no=1,
        block_id="blk-para",
        content_hash="hash-para",
        content_text=(
            "Notched Charpy impact is 12 kJ/m2 (ISO 179/1eA). "
            "Unnotched Charpy impact is 80 kJ/m2 (ISO 179/1eU)."
        ),
    )
    cand = ExtractedPropertyCandidate(
        property_name_std="notched_impact_kj_m2",
        property_name_raw="Notched Charpy impact",
        raw_value_str="12",
        raw_unit="kJ/m2",
        test_standard_raw="ISO 179/1eA",
        evidence_quote="Notched Charpy impact is 12 kJ/m2 (ISO 179/1eA)",
        evidence_page=1,
    )
    store = GradeStore()
    store.register_grade(grade_id=_PRIMARY_ID, canonical_grade=_PRIMARY_GRADE, polymer_family="PA66")
    draft = verify_extracted_candidate(cand, para, _ctx(family="PA66"), store)
    assert "unnotched_impact_mismatch" not in draft.reason_codes
    assert draft.review_status == "auto_approved"


def test_loi_out_of_bounds_gate() -> None:
    pa11_100 = _verify_table_row(
        family="PA11",
        prop_std="limiting_oxygen_index",
        prop_label="LOI",
        raw_value="100",
        raw_unit="%",
        test_standard_raw="ASTM D2863",
    )
    assert "loi_out_of_bounds" in pa11_100.reason_codes
    assert pa11_100.is_safe_deferral is False
    assert pa11_100.review_status == "pending_review"

    ptfe_98 = _verify_table_row(
        family="PTFE",
        prop_std="limiting_oxygen_index",
        prop_label="LOI",
        raw_value="98",
        raw_unit="%",
        test_standard_raw="ASTM D2863",
    )
    assert "loi_out_of_bounds" in ptfe_98.reason_codes

    ptfe_dash = _verify_table_row(
        family="PTFE",
        prop_std="limiting_oxygen_index",
        prop_label="LOI",
        raw_value="95",
        raw_unit="%",
        test_standard_raw="-",
    )
    assert "loi_out_of_bounds" in ptfe_dash.reason_codes

    pa66_70 = _verify_table_row(
        family="PA66",
        prop_std="limiting_oxygen_index",
        prop_label="LOI",
        raw_value="70",
        raw_unit="%",
        test_standard_raw="ASTM D2863",
    )
    assert "loi_out_of_bounds" in pa66_70.reason_codes

    ptfe_valid = _verify_table_row(
        family="PTFE",
        prop_std="limiting_oxygen_index",
        prop_label="LOI",
        raw_value="95",
        raw_unit="%",
        test_standard_raw="ASTM D2863",
        ground_standard=True,
    )
    assert ptfe_valid.review_status == "auto_approved"

    pvdf_valid = _verify_table_row(
        family="PVDF",
        prop_std="limiting_oxygen_index",
        prop_label="LOI",
        raw_value="70",
        raw_unit="%",
        test_standard_raw="ISO 4589-2",
        ground_standard=True,
    )
    assert pvdf_valid.review_status == "auto_approved"

    pa66_valid = _verify_table_row(
        family="PA66",
        prop_std="limiting_oxygen_index",
        prop_label="LOI",
        raw_value="28",
        raw_unit="%",
        test_standard_raw="ISO 4589-2",
        ground_standard=True,
    )
    assert pa66_valid.review_status == "auto_approved"


@pytest.mark.parametrize("family", ["PC", "ABS", "PMMA", "PEI", "PES", "PSU", "PPSU"])
def test_amorphous_polymer_melting_temp_blocked(family: str) -> None:
    draft = _verify_table_row(
        family=family,
        prop_std="melting_temp",
        prop_label="Melting temperature",
        raw_value="280",
        raw_unit="°C",
    )
    assert "amorphous_polymer_melting_temp" in draft.reason_codes
    assert draft.is_safe_deferral is False
    assert draft.review_status == "pending_review"


@pytest.mark.parametrize("family", ["PS", "SAN", "PVC", "PPO"])
def test_amorphous_polymer_extended_families_blocked_directly(family: str) -> None:
    from polymer_kb.ingestion.verifier import _check_scientific_gates, _Norm

    norm = _Norm(
        ok=True,
        value_relation="exact",
        si_lower=240.0,
        si_upper=240.0,
        si_lower_inclusive=True,
        si_upper_inclusive=True,
        is_approximate=False,
        si_unit="degC",
        enum_value_std=None,
        property_category="Thermal",
        test_standard_family=None,
        specimen_code=None,
    )
    block = _table_block(prop_label="Melting temperature", value_text="240", unit="°C")
    cand = ExtractedPropertyCandidate(
        property_name_std="melting_temp",
        property_name_raw="Melting temperature",
        raw_value_str="240",
        raw_unit="°C",
        source_row_idx=1,
        source_col_idx=1,
    )
    reasons = _check_scientific_gates(
        cand,
        norm,
        col_headers=["Value"],
        row_headers=["Melting temperature"],
        cell_text="240",
        grid=block.table_grid_json or {},
        block=block,
        resolved_family=family,
    )
    assert "amorphous_polymer_melting_temp" in reasons


@pytest.mark.parametrize(
    "label",
    [
        "Melt temperature, range",
        "Barrel temp",
        "Nozzle temp",
        "Processing temp",
        "Molding temperature",
        "Moulding temperature",
        "Injection temp",
        "料筒温度",
        "注塑温度",
        "熔体温度范围",
    ],
)
def test_processing_temp_as_melting_temp_blocked(label: str) -> None:
    draft = _verify_table_row(
        family="PA66",
        prop_std="melting_temp",
        prop_label=label,
        raw_value="280-300",
        raw_unit="°C",
    )
    assert "processing_temp_as_melting_temp" in draft.reason_codes
    assert draft.is_safe_deferral is False
    assert draft.review_status == "pending_review"


def test_uppercase_tm_trademark_does_not_bypass_processing_temp_gate() -> None:
    draft = _verify_table_row(
        family="PA66",
        prop_std="melting_temp",
        prop_label="Barrel temp",
        raw_value="280-300",
        raw_unit="°C",
        header="Grivory TM",
    )
    assert "processing_temp_as_melting_temp" in draft.reason_codes
    assert draft.is_safe_deferral is False
    assert draft.review_status == "pending_review"


def test_loi_extended_fluoropolymer_whitelist() -> None:
    from polymer_kb.ingestion.verifier import _check_scientific_gates, _Norm

    norm = _Norm(
        ok=True,
        value_relation="exact",
        si_lower=95.0,
        si_upper=95.0,
        si_lower_inclusive=True,
        si_upper_inclusive=True,
        is_approximate=False,
        si_unit="%",
        enum_value_std=None,
        property_category="Flame",
        test_standard_family="ASTM D2863",
        specimen_code=None,
    )
    block = _table_block(prop_label="LOI", value_text="95", unit="%", method="ASTM D2863")
    cand = ExtractedPropertyCandidate(
        property_name_std="limiting_oxygen_index",
        property_name_raw="LOI",
        raw_value_str="95",
        raw_unit="%",
        test_standard_raw="ASTM D2863",
        source_row_idx=1,
        source_col_idx=2,
    )
    for fam in ("PTFE", "PVDF", "FEP", "PFA", "ETFE"):
        assert (
            _check_scientific_gates(
                cand,
                norm,
                col_headers=["Value"],
                row_headers=["LOI"],
                cell_text="95",
                grid=block.table_grid_json or {},
                block=block,
                resolved_family=fam,
            )
            == []
        ), fam


def test_crystalline_pa66_melting_temp_passes() -> None:
    draft = _verify_table_row(
        family="PA66",
        prop_std="melting_temp",
        prop_label="Melting temperature, Tm",
        raw_value="262",
        raw_unit="°C",
        test_standard_raw="ISO 11357-3",
        ground_standard=True,
    )
    assert draft.review_status == "auto_approved"


@pytest.mark.parametrize(
    "label",
    [
        "Water absorption, saturation",
        "Water absorption, saturated",
        "Water absorption, equilibrium",
        "Humidity absorption (50% RH)",
        "饱和吸水率",
        "平衡吸水率",
    ],
)
def test_saturated_water_absorption_as_24h_blocked(label: str) -> None:
    draft = _verify_table_row(
        family="PA66",
        prop_std="water_absorption_24h",
        prop_label=label,
        raw_value="2.8",
        raw_unit="%",
    )
    assert "saturated_water_absorption_as_24h" in draft.reason_codes
    assert draft.is_safe_deferral is False
    assert draft.review_status == "pending_review"


@pytest.mark.parametrize(
    "label",
    [
        "Water absorption 24h",
        "Water absorption, 23°C, 24 hr",
        "Water absorption 24 hours",
        "24小时吸水率",
        "Water absorption (24h, 23°C, 50% RH)",
    ],
)
def test_water_absorption_24h_valid_passes(label: str) -> None:
    draft = _verify_table_row(
        family="PA66",
        prop_std="water_absorption_24h",
        prop_label=label,
        raw_value="1.5",
        raw_unit="%",
    )
    assert draft.review_status == "auto_approved"
