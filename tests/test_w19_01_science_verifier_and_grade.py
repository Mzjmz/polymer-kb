"""Wave 19 Slice 1 (W19-01): science verifier hardening, grade resolver & extractor guardrails."""

from __future__ import annotations

from typing import Any

import pytest

from polymer_kb.domain.intervals import InvalidIntervalError
from polymer_kb.domain.properties import (
    _DIMENSIONLESS_PLACEHOLDER_UNITS,
    PROPERTY_VOCABULARY,
    _strip_matching_trailing_unit,
    normalize_property_value,
)
from polymer_kb.ingestion.block_builder import ParsedBlockDraft
from polymer_kb.ingestion.extractor import _SYSTEM_PROMPT, ExtractedPropertyCandidate
from polymer_kb.ingestion.grade_resolver import (
    DocumentGradeContext,
    GradeStore,
    _is_non_grade_header,
    resolve_or_create_grade_id,
)
from polymer_kb.ingestion.verifier import (
    _AMORPHOUS_POLYMER_FAMILIES,
    _DIMENSIONLESS_UNITS,
    _UNNOTCHED_SPECIMEN_CODES,
    _check_scientific_gates,
    _Norm,
    verify_extracted_candidate,
)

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
    cell_markers: list[str] | None = None,
    row_header_markers: list[str] | None = None,
    footnote_map: dict[str, str] | None = None,
    block_caption: str | None = None,
    grid_caption: str | None = None,
) -> ParsedBlockDraft:
    if method is not None:
        rows = [
            [_cell("Property"), _cell("Test Method"), _cell(header), _cell("Unit")],
            [
                _cell(prop_label, markers=row_header_markers),
                _cell(method, row_headers=[prop_label], col_headers=["Test Method"]),
                _cell(
                    value_text,
                    row_headers=[prop_label],
                    col_headers=[header],
                    markers=cell_markers,
                ),
                _cell(unit, row_headers=[prop_label], col_headers=["Unit"]),
            ],
        ]
    else:
        rows = [
            [_cell("Property"), _cell(header), _cell("Unit")],
            [
                _cell(prop_label, markers=row_header_markers),
                _cell(
                    value_text,
                    row_headers=[prop_label],
                    col_headers=[header],
                    markers=cell_markers,
                ),
                _cell(unit, row_headers=[prop_label], col_headers=["Unit"]),
            ],
        ]
    grid: dict[str, Any] = {
        "has_valid_header": True,
        "header_row_count": 1,
        "num_rows": len(rows),
        "num_cols": len(rows[0]),
        "cells": rows,
        "footnote_map": dict(footnote_map or {}),
    }
    if grid_caption is not None:
        grid["caption"] = grid_caption
    return ParsedBlockDraft(
        doc_id="doc-w19",
        parser_run_id="run-w19",
        block_type="table",
        page_no=1,
        block_id="blk-w19",
        content_hash="hash-w19",
        caption=block_caption,
        table_grid_json=grid,
        content_text=None,
        safe_deferral=False,
    )


def _ctx(
    family: str = "PA66",
    *,
    primary: str = _PRIMARY_GRADE,
    primary_id: str = _PRIMARY_ID,
    single: bool = True,
) -> DocumentGradeContext:
    return DocumentGradeContext(
        primary_grade_id=primary_id,
        primary_canonical_grade=primary,
        is_single_grade_table=single,
        polymer_family=family,
        doc_id="doc-w19",
    )


def _norm(
    *,
    si_unit: str = "kJ/m2",
    si_value: float = 75.0,
    specimen_code: str | None = None,
) -> _Norm:
    return _Norm(
        ok=True,
        value_relation="exact",
        si_lower=si_value,
        si_upper=si_value,
        si_lower_inclusive=True,
        si_upper_inclusive=True,
        is_approximate=False,
        si_unit=si_unit,
        enum_value_std=None,
        property_category="Mechanical",
        test_standard_family=None,
        specimen_code=specimen_code,
    )


def _verify_table_row(
    *,
    family: str = "PA66",
    prop_std: str,
    prop_label: str,
    raw_value: str,
    raw_unit: str | None,
    test_standard_raw: str | None = None,
    method_cell: str | None = None,
    cell_markers: list[str] | None = None,
    row_header_markers: list[str] | None = None,
    footnote_map: dict[str, str] | None = None,
    block_caption: str | None = None,
    grid_caption: str | None = None,
    ground_standard: bool = False,
) -> Any:
    effective_method = (
        method_cell
        if method_cell is not None
        else (test_standard_raw if ground_standard else None)
    )
    block = _table_block(
        prop_label=prop_label,
        value_text=raw_value,
        unit=raw_unit or "",
        method=effective_method,
        cell_markers=cell_markers,
        row_header_markers=row_header_markers,
        footnote_map=footnote_map,
        block_caption=block_caption,
        grid_caption=grid_caption,
    )
    col_idx = 2 if effective_method is not None else 1
    cand = ExtractedPropertyCandidate(
        property_name_std=prop_std,
        property_name_raw=prop_label,
        raw_value_str=raw_value,
        raw_unit=raw_unit,
        test_standard_raw=test_standard_raw,
        source_row_idx=1,
        source_col_idx=col_idx,
        evidence_page=1,
    )
    store = GradeStore()
    store.register_grade(
        grade_id=_PRIMARY_ID,
        canonical_grade=_PRIMARY_GRADE,
        polymer_family=family,
    )
    return verify_extracted_candidate(cand, block, _ctx(family=family), store)


# ---------------------------------------------------------------------------
# 1. Vocabulary & unitless consistency
# ---------------------------------------------------------------------------


def test_vocabulary_locked_and_unitless_consistent() -> None:
    assert len(PROPERTY_VOCABULARY) == 33
    assert "unitless" in _DIMENSIONLESS_PLACEHOLDER_UNITS
    assert "unitless" in _DIMENSIONLESS_UNITS
    assert _strip_matching_trailing_unit("3.5 unitless", "unitless", "dielectric_constant") is None
    with pytest.raises(InvalidIntervalError):
        normalize_property_value("dielectric_constant", "3.5 unitless", "unitless")


# ---------------------------------------------------------------------------
# 2. Unnotched & Reverse Notched impact gates (2eU/2fU, reverse notched, ZH)
# ---------------------------------------------------------------------------


def test_unnotched_specimen_codes_include_2eu_2fu() -> None:
    assert {"1eu", "1fu", "2eu", "2fu", "1u", "2u", "u"} <= _UNNOTCHED_SPECIMEN_CODES


@pytest.mark.parametrize(
    ("prop_std", "prop_label", "raw_value", "raw_unit", "std"),
    [
        ("notched_impact_j_m", "Izod Impact, Reverse Notched, 3.2 mm", "470", "J/m", "ASTM D256"),
        ("notched_impact_j_m", "Izod Impact, reverse-notched", "420", "J/m", "ASTM D256"),
        ("notched_impact_j_m", "Izod Impact, Reversed Notched", "420", "J/m", "ASTM D256"),
        ("notched_impact_j_m", "反向缺口冲击强度", "450", "J/m", "ASTM D256"),
        ("notched_impact_kj_m2", "反缺口冲击", "38", "kJ/m2", "ISO 180"),
        ("notched_impact_kj_m2", "Charpy impact", "75", "kJ/m2", "ISO 179/2eU"),
        ("notched_impact_kj_m2", "Charpy impact", "75", "kJ/m2", "ISO 179/2fU"),
        ("notched_impact_kj_m2", "Charpy impact", "75", "kJ/m2", "ISO 179-2eU"),
        ("notched_impact_kj_m2", "Charpy impact", "75", "kJ/m2", "ISO 179 2 eU"),
    ],
)
def test_reverse_notched_and_2eu_2fu_blocked(
    prop_std: str,
    prop_label: str,
    raw_value: str,
    raw_unit: str,
    std: str | None,
) -> None:
    draft = _verify_table_row(
        prop_std=prop_std,
        prop_label=prop_label,
        raw_value=raw_value,
        raw_unit=raw_unit,
        test_standard_raw=std,
    )
    assert "unnotched_impact_mismatch" in draft.reason_codes
    assert draft.review_status == "pending_review"
    assert draft.is_safe_deferral is False


@pytest.mark.parametrize("specimen", ["2eU", "2fU", "2eu", "2fu"])
def test_2eu_2fu_specimen_code_blocked_directly(specimen: str) -> None:
    block = _table_block(prop_label="Charpy impact", value_text="75", unit="kJ/m2")
    cand = ExtractedPropertyCandidate(
        property_name_std="notched_impact_kj_m2",
        property_name_raw="Charpy impact",
        raw_value_str="75",
        raw_unit="kJ/m2",
        source_row_idx=1,
        source_col_idx=1,
    )
    reasons = _check_scientific_gates(
        cand,
        _norm(specimen_code=specimen),
        col_headers=["Value"],
        row_headers=["Charpy impact"],
        cell_text="75",
        grid=block.table_grid_json or {},
        block=block,
        resolved_family="PA66",
    )
    assert "unnotched_impact_mismatch" in reasons


@pytest.mark.parametrize(
    ("prop_std", "prop_label", "raw_value", "raw_unit", "std"),
    [
        ("notched_impact_j_m", "Notched Izod", "85", "J/m", "ASTM D256"),
        ("notched_impact_kj_m2", "Izod impact", "9", "kJ/m2", "ISO 180/1A"),
        ("notched_impact_kj_m2", "Charpy impact", "12", "kJ/m2", "ISO 179/1eA"),
    ],
)
def test_regular_notched_impact_not_false_positived(
    prop_std: str,
    prop_label: str,
    raw_value: str,
    raw_unit: str,
    std: str,
) -> None:
    draft = _verify_table_row(
        prop_std=prop_std,
        prop_label=prop_label,
        raw_value=raw_value,
        raw_unit=raw_unit,
        test_standard_raw=std,
        ground_standard=True,
    )
    assert "unnotched_impact_mismatch" not in draft.reason_codes
    assert draft.review_status == "auto_approved"


# ---------------------------------------------------------------------------
# 3. Amorphous polymer families expanded: COC, COP, MABS, PAI
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("family", ["COC", "COP", "MABS", "PAI"])
def test_extended_amorphous_families_block_melting_temp(family: str) -> None:
    assert family in _AMORPHOUS_POLYMER_FAMILIES
    block = _table_block(prop_label="Melting temperature", value_text="260", unit="°C")
    cand = ExtractedPropertyCandidate(
        property_name_std="melting_temp",
        property_name_raw="Melting temperature",
        raw_value_str="260",
        raw_unit="°C",
        source_row_idx=1,
        source_col_idx=1,
    )
    reasons = _check_scientific_gates(
        cand,
        _norm(si_unit="degC", si_value=260.0),
        col_headers=["Value"],
        row_headers=["Melting temperature"],
        cell_text="260",
        grid=block.table_grid_json or {},
        block=block,
        resolved_family=family,
    )
    assert "amorphous_polymer_melting_temp" in reasons


# ---------------------------------------------------------------------------
# 4. Footnotes & captions included in scientific gate context (without leak)
# ---------------------------------------------------------------------------


def test_bound_footnote_blocks_unnotched_saturated_and_processing_temp() -> None:
    unnotched = _verify_table_row(
        prop_std="notched_impact_kj_m2",
        prop_label="Charpy impact",
        raw_value="65",
        raw_unit="kJ/m2",
        cell_markers=["a"],
        footnote_map={"a": "Measured on unnotched specimen (ISO 179/1eU)."},
    )
    assert "unnotched_impact_mismatch" in unnotched.reason_codes
    assert unnotched.review_status == "pending_review"

    saturated = _verify_table_row(
        prop_std="water_absorption_24h",
        prop_label="Water absorption",
        raw_value="2.8",
        raw_unit="%",
        row_header_markers=["b"],
        footnote_map={"b": "Measured at saturation in water at 23°C."},
    )
    assert "saturated_water_absorption_as_24h" in saturated.reason_codes
    assert saturated.review_status == "pending_review"

    proc_temp = _verify_table_row(
        prop_std="melting_temp",
        prop_label="Melt temp",
        raw_value="290",
        raw_unit="°C",
        cell_markers=["c"],
        footnote_map={"c": "Recommended barrel temp during injection molding."},
    )
    assert "processing_temp_as_melting_temp" in proc_temp.reason_codes
    assert proc_temp.review_status == "pending_review"


def test_unrelated_footnote_does_not_poison_valid_row() -> None:
    draft = _verify_table_row(
        prop_std="notched_impact_kj_m2",
        prop_label="Charpy notched impact",
        raw_value="12",
        raw_unit="kJ/m2",
        test_standard_raw="ISO 179/1eA",
        ground_standard=True,
        cell_markers=["a"],
        footnote_map={
            "a": "Specimen conditioned dry as molded.",
            "b": "Measured on unnotched specimen (ISO 179/1eU).",
        },
    )
    assert "unnotched_impact_mismatch" not in draft.reason_codes
    assert draft.review_status == "auto_approved"


def test_table_block_caption_and_grid_caption_enforce_gates() -> None:
    from_block = _verify_table_row(
        prop_std="notched_impact_j_m",
        prop_label="Izod impact",
        raw_value="400",
        raw_unit="J/m",
        block_caption="Table 2. Unnotched impact properties",
    )
    assert "unnotched_impact_mismatch" in from_block.reason_codes

    from_grid = _verify_table_row(
        prop_std="water_absorption_24h",
        prop_label="Water absorption",
        raw_value="3.1",
        raw_unit="%",
        grid_caption="Table 3. Equilibrium moisture absorption data",
    )
    assert "saturated_water_absorption_as_24h" in from_grid.reason_codes

    proc_caption = _verify_table_row(
        prop_std="melting_temp",
        prop_label="Melt temp",
        raw_value="295",
        raw_unit="°C",
        block_caption="Recommended processing temp profile",
    )
    assert "processing_temp_as_melting_temp" in proc_caption.reason_codes

    para = ParsedBlockDraft(
        doc_id="doc-w19",
        parser_run_id="run-w19",
        block_type="paragraph",
        page_no=1,
        block_id="blk-w19-p",
        content_hash="hash-w19-p",
        caption="Reverse notched Izod test summary",
        content_text="Impact strength is 470 J/m.",
    )
    cand = ExtractedPropertyCandidate(
        property_name_std="notched_impact_j_m",
        property_name_raw="Izod impact",
        raw_value_str="470",
        raw_unit="J/m",
        evidence_quote="Impact strength is 470 J/m.",
        evidence_page=1,
    )
    store = GradeStore()
    store.register_grade(
        grade_id=_PRIMARY_ID,
        canonical_grade=_PRIMARY_GRADE,
        polymer_family="PA66",
    )
    para_draft = verify_extracted_candidate(cand, para, _ctx(family="PA66"), store)
    assert "unnotched_impact_mismatch" in para_draft.reason_codes


def test_mixed_table_captions_do_not_false_positive_explicit_rows() -> None:
    # Mixed impact caption must NOT reject row with explicit notched ISO 179/1eA or Notched label.
    mixed_notched = _verify_table_row(
        prop_std="notched_impact_kj_m2",
        prop_label="Charpy Notched Impact",
        raw_value="12",
        raw_unit="kJ/m2",
        test_standard_raw="ISO 179/1eA",
        ground_standard=True,
        block_caption="Table 2. Mechanical & Unnotched Impact Properties",
    )
    assert "unnotched_impact_mismatch" not in mixed_notched.reason_codes
    assert mixed_notched.review_status == "auto_approved"

    # Mixed Chinese impact caption with explicit 缺口 row passes.
    mixed_zh = _verify_table_row(
        prop_std="notched_impact_kj_m2",
        prop_label="缺口冲击强度",
        raw_value="11",
        raw_unit="kJ/m2",
        block_caption="表2. 缺口与无缺口冲击性能",
    )
    assert "unnotched_impact_mismatch" not in mixed_zh.reason_codes
    assert mixed_zh.review_status == "auto_approved"

    # Ambiguous sibling row in the same mixed table still gets blocked by caption fallback.
    ambiguous_in_mixed = _verify_table_row(
        prop_std="notched_impact_kj_m2",
        prop_label="Charpy impact",
        raw_value="65",
        raw_unit="kJ/m2",
        block_caption="Table 2. Mechanical & Unnotched Impact Properties",
    )
    assert "unnotched_impact_mismatch" in ambiguous_in_mixed.reason_codes
    assert ambiguous_in_mixed.review_status == "pending_review"

    # Mixed water-absorption caption must NOT reject explicit 24h row.
    mixed_water = _verify_table_row(
        prop_std="water_absorption_24h",
        prop_label="Water absorption 24h",
        raw_value="1.5",
        raw_unit="%",
        block_caption="Table 3. Equilibrium and 24h moisture data",
    )
    assert "saturated_water_absorption_as_24h" not in mixed_water.reason_codes
    assert mixed_water.review_status == "auto_approved"

    # Mixed thermal caption must NOT reject explicit DSC / Tm row.
    mixed_tm = _verify_table_row(
        prop_std="melting_temp",
        prop_label="Melting point (DSC)",
        raw_value="262",
        raw_unit="°C",
        test_standard_raw="ISO 11357-3",
        ground_standard=True,
        grid_caption="Table 4. Processing temp and thermal properties",
    )
    assert "processing_temp_as_melting_temp" not in mixed_tm.reason_codes
    assert mixed_tm.review_status == "auto_approved"


# ---------------------------------------------------------------------------
# 5. Grade resolver: polluted bound record, leading chars, HDT, time suffix
# ---------------------------------------------------------------------------


def test_complete_primary_never_returns_polluted_bound_record() -> None:
    store = GradeStore()
    store.register_grade(
        grade_id="grade_polluted",
        canonical_grade=") VALUES2",
        polymer_family="PA66",
    )
    ctx = DocumentGradeContext(
        primary_grade_id="grade_polluted",
        primary_canonical_grade="Zytel 70G33L",
        is_single_grade_table=True,
        polymer_family="PA66",
        doc_id="doc-w19",
    )
    for raw in (None, "70G33L"):
        res = resolve_or_create_grade_id(raw, ctx, store)
        assert res.resolved is False
        assert res.grade_id is None
        assert res.failure_reason == "missing_primary_grade"


@pytest.mark.parametrize(
    "garbage",
    [
        "-values",
        "–note",
        "—dash",
        ">100",
        "<0.5",
        "≥50",
        "≤10",
        "~25",
        ":colon",
        ";semi",
        "#12",
        "%wt",
        "HDT 0.45 MPa",
        "HDT/Cf",
        "HDT/A",
        "HDT/B",
        "HDT-A",
        "HDT-B",
        "HDT A",
        "HDT B",
        "10 HR",
        "2 H",
        "500 H",
        "1000 H",
        "1000H",
        "2000hrs",
        "2000HRS",
        "5000h",
        "24 HRS",
        "48 hrs",
        "24h",
        "24 h",
        "24 hours",
        "Water 24h",
        "168 hr",
        "Soaked 24HRS",
        "Sample 24HRS",
    ],
)
def test_new_non_grade_headers_rejected(garbage: str) -> None:
    assert _is_non_grade_header(garbage) is True
    ctx = DocumentGradeContext(polymer_family="MULTI", allow_sample_codes=False)
    res = resolve_or_create_grade_id(garbage, ctx, GradeStore())
    assert res.resolved is False
    assert res.grade_id is None


@pytest.mark.parametrize(
    "valid_grade",
    [
        "Zytel 70G33HR",
        "Zytel 70G33HRS",
        "Amodel A-1133 HR",
        "Makrolon 2405 HR",
        "Grilon TS 30 HR",
        "a3hr",
        "325hrs",
        "A200RH",
    ],
)
def test_hr_hrs_rh_suffix_grades_preserved(valid_grade: str) -> None:
    assert _is_non_grade_header(valid_grade) is False


# ---------------------------------------------------------------------------
# 6. Extractor prompt guardrail
# ---------------------------------------------------------------------------


def test_extractor_prompt_forbids_unnotched_and_reverse_notched_mapping() -> None:
    for token in (
        "ISO 179/1eU",
        "1fU",
        "2eU",
        "2fU",
        "ISO 180/1U",
        "2U",
        "ASTM D4812",
        "Unnotched",
        "Reverse Notched",
        "ASTM D256-E",
        "notched_impact_kj_m2",
        "notched_impact_j_m",
    ):
        assert token in _SYSTEM_PROMPT
