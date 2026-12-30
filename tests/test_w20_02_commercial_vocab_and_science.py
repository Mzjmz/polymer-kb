"""Wave 20 Slice 2 tests: 26->33 commercial property expansion, scientific gates,
5-direction anisotropy (IN_PLANE/THROUGH_PLANE), router support, and v2_a_052 fix.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from polymer_kb.api.app import create_app
from polymer_kb.api.schemas import ReviewDecisionRequest
from polymer_kb.domain.conditions import (
    VALID_DIRECTIONS,
    TestCondition,
    conditions_equal,
)
from polymer_kb.domain.intervals import parse_value_expression
from polymer_kb.domain.properties import (
    PROPERTY_VOCABULARY,
    UnsupportedUnitError,
    normalize_property_value,
)
from polymer_kb.ingestion.block_builder import ParsedBlockDraft
from polymer_kb.ingestion.conflicts import _VALID_DIRECTIONS
from polymer_kb.ingestion.extractor import (
    _SYSTEM_PROMPT,
    ExtractedPropertyCandidate,
)
from polymer_kb.ingestion.grade_resolver import (
    DocumentGradeContext,
    GradeStore,
)
from polymer_kb.ingestion.verifier import verify_extracted_candidate
from polymer_kb.query.models import MultiPropertyFilterQuery, PropertyPredicate
from polymer_kb.query.pg_gate import _MIN_IS_BETTER_PROPS, _extract_direction
from polymer_kb.query.router import (
    _find_grades,
    parse_structured_query,
    route_query,
)
from polymer_kb.sync.property_card import PROPERTY_ZH_LABELS

ROOT = Path(__file__).resolve().parent.parent

_NEW_7 = (
    "unnotched_impact_kj_m2",
    "unnotched_impact_j_m",
    "shore_hardness_d",
    "shore_hardness_a",
    "surface_resistivity",
    "dielectric_strength",
    "thermal_conductivity",
)


def _ctx(family: str = "PA66") -> DocumentGradeContext:
    return DocumentGradeContext(
        primary_grade_id="grade-1",
        primary_canonical_grade="Zytel 70G33L",
        is_single_grade_table=True,
        polymer_family=family,
    )


def _store() -> GradeStore:
    store = GradeStore()
    store.register_grade(
        grade_id="grade-1",
        canonical_grade="Zytel 70G33L",
        polymer_family="PA66",
    )
    return store


def _verify_table(
    prop: str,
    prop_raw: str,
    raw_val: str,
    raw_unit: str | None,
    *,
    std: str | None = None,
    thickness_mm: float | None = None,
    direction: str | None = None,
    caption: str = "",
    footnote_map: dict[str, str] | None = None,
    cell_markers: list[str] | None = None,
    col_extra: str = "",
    row_text_override: str | None = None,
) -> Any:
    col_header = f"Zytel 70G33L {col_extra}".strip()
    cell_text = raw_val if row_text_override is None else row_text_override
    grid: dict[str, Any] = {
        "has_valid_header": True,
        "header_row_count": 1,
        "num_rows": 2,
        "num_cols": 3,
        "footnote_map": footnote_map or {},
        "cells": [
            [
                {"text": "Property", "row_headers": [], "col_headers": []},
                {"text": col_header, "row_headers": [], "col_headers": []},
                {"text": "Test Method", "row_headers": [], "col_headers": []},
            ],
            [
                {"text": prop_raw, "row_headers": [prop_raw], "col_headers": ["Property"]},
                {
                    "text": cell_text,
                    "row_headers": [prop_raw],
                    "col_headers": [col_header],
                    "footnote_markers": cell_markers or [],
                },
                {"text": std or "", "row_headers": [prop_raw], "col_headers": ["Test Method"]},
            ],
        ],
    }
    block = ParsedBlockDraft(
        doc_id="doc-w20-02",
        block_id="blk-w20-02",
        parser_run_id="run-w20-02",
        block_type="table",
        page_no=1,
        reading_order_idx=0,
        content_hash="a" * 64,
        content_text=f"{prop_raw} {cell_text} {std or ''}",
        caption=caption,
        table_grid_json=grid,
    )
    cand = ExtractedPropertyCandidate(
        property_name_std=prop,
        property_name_raw=prop_raw,
        grade_raw="Zytel 70G33L",
        value_role="typical",
        raw_value_str=raw_val,
        raw_unit=raw_unit,
        test_standard_raw=std,
        condition_state="unspecified",
        condition_thickness_mm=thickness_mm,
        condition_direction=direction,
        source_row_idx=1,
        source_col_idx=1,
        evidence_page=1,
    )
    return verify_extracted_candidate(cand, block, _ctx(), _store())


# ---------------------------------------------------------------------------
# 1. sql/010 migration contract & vocabulary 26 -> 33 ordering
# ---------------------------------------------------------------------------


def test_sql_010_contract_idempotent_and_v1_guarded() -> None:
    sql_path = ROOT / "sql" / "010_commercial_property_expansion.sql"
    assert sql_path.is_file()
    text = sql_path.read_text(encoding="utf-8")
    assert "DO NOT run against frozen v1 (polymer_kb)" in text
    assert "chk_mp_condition_direction" in text
    assert "DROP CONSTRAINT IF EXISTS chk_mp_condition_direction" in text
    assert "'IN_PLANE'" in text
    assert "'THROUGH_PLANE'" in text
    assert "CREATE TABLE" not in text.upper()


def test_vocabulary_appended_to_33_and_zh_labels_and_prompt() -> None:
    keys = tuple(PROPERTY_VOCABULARY)
    assert len(keys) == 33
    assert keys[26:33] == _NEW_7
    for name in _NEW_7:
        assert name in PROPERTY_ZH_LABELS
        assert name in _SYSTEM_PROMPT
    assert "33-name vocabulary" in _SYSTEM_PROMPT
    assert "33 standard properties" in _SYSTEM_PROMPT
    assert "thermal_conductivity" not in _MIN_IS_BETTER_PROPS


# ---------------------------------------------------------------------------
# 2. Unit conversions, case sensitivity, strict bounds, and cross-unit rejects
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("prop", "raw", "unit", "expected", "si_unit"),
    [
        ("unnotched_impact_kj_m2", "85", "kJ/m^2", 85.0, "kJ/m2"),
        ("unnotched_impact_kj_m2", "85", "kJ/m²", 85.0, "kJ/m2"),
        ("unnotched_impact_kj_m2", "85", "kJ m-2", 85.0, "kJ/m2"),
        ("unnotched_impact_kj_m2", "85", "mJ/mm^2", 85.0, "kJ/m2"),
        ("unnotched_impact_kj_m2", "85000", "J/m2", 85.0, "kJ/m2"),
        ("unnotched_impact_j_m", "450", "J/m", 450.0, "J/m"),
        ("unnotched_impact_j_m", "4.5", "J/cm", 450.0, "J/m"),
        ("unnotched_impact_j_m", "10", "ft-lb/in", 533.7866, "J/m"),
        ("unnotched_impact_j_m", "10", "ft·lbf/in", 533.7866, "J/m"),
        ("unnotched_impact_j_m", "5", "kgf·cm/cm", 490.3325, "J/m"),
        ("shore_hardness_d", "75", "Shore D", 75.0, "Shore D"),
        ("shore_hardness_d", "80", "HD", 80.0, "Shore D"),
        ("shore_hardness_d", "72", "Scale D", 72.0, "Shore D"),
        ("shore_hardness_a", "85", "Shore A", 85.0, "Shore A"),
        ("shore_hardness_a", "90", "HA", 90.0, "Shore A"),
        ("shore_hardness_a", "65", "Scale A", 65.0, "Shore A"),
        ("surface_resistivity", "1e13", "Ohm/sq", 1e13, "Ohm/sq"),
        ("surface_resistivity", "1E15", "Ω/sq", 1e15, "Ohm/sq"),
        ("surface_resistivity", "2.5e12", "Ohm/□", 2.5e12, "Ohm/sq"),
        ("surface_resistivity", "5e10", "Ω/□", 5e10, "Ohm/sq"),
        ("surface_resistivity", "2", "TOhm/sq", 2e12, "Ohm/sq"),
        ("surface_resistivity", "3", "GOhm/sq", 3e9, "Ohm/sq"),
        ("surface_resistivity", "4", "MOhm/sq", 4e6, "Ohm/sq"),
        ("surface_resistivity", "5", "kOhm/sq", 5e3, "Ohm/sq"),
        ("surface_resistivity", "6", "mOhm/sq", 6e-3, "Ohm/sq"),
        ("dielectric_strength", "28", "kV/mm", 28.0, "kV/mm"),
        ("dielectric_strength", "28", "kV mm-1", 28.0, "kV/mm"),
        ("dielectric_strength", "28", "MV/m", 28.0, "kV/mm"),
        ("dielectric_strength", "500", "V/mil", 500 * 0.0393700787, "kV/mm"),
        ("dielectric_strength", "250", "kV/cm", 25.0, "kV/mm"),
        ("dielectric_strength", "25000", "V/mm", 25.0, "kV/mm"),
        ("thermal_conductivity", "0.28", "W/(m*K)", 0.28, "W/(m*K)"),
        ("thermal_conductivity", "1.5", "W/m·K", 1.5, "W/(m*K)"),
        ("thermal_conductivity", "2.0", "W/mK", 2.0, "W/(m*K)"),
        ("thermal_conductivity", "0.35", "W/(m·K)", 0.35, "W/(m*K)"),
        ("thermal_conductivity", "0.25", "W m-1K-1", 0.25, "W/(m*K)"),
        ("thermal_conductivity", "3.2", "W·m^-1·K^-1", 3.2, "W/(m*K)"),
        ("thermal_conductivity", "10", "BTU·in/(h·ft²·°F)", 1.442279, "W/(m*K)"),
        ("thermal_conductivity", "10", "BTU*in/(h*ft2*F)", 1.442279, "W/(m*K)"),
    ],
)
def test_new_7_property_unit_conversions(
    prop: str, raw: str, unit: str, expected: float, si_unit: str
) -> None:
    res = normalize_property_value(prop, raw, unit)
    assert res.ok is True, f"{prop} {raw} {unit} failed: {res.failure_reason}"
    assert res.si_unit == si_unit
    assert res.si_lower is not None and math.isclose(res.si_lower, expected, rel_tol=1e-6)


@pytest.mark.parametrize(
    ("prop", "bad_unit"),
    [
        ("unnotched_impact_kj_m2", "J/m"),
        ("unnotched_impact_kj_m2", "ft-lb/in"),
        ("unnotched_impact_j_m", "kJ/m^2"),
        ("unnotched_impact_j_m", "kJ/m²"),
        ("shore_hardness_d", "Shore A"),
        ("shore_hardness_d", "HA"),
        ("shore_hardness_d", "Shore OO"),
        ("shore_hardness_d", "Rockwell"),
        ("shore_hardness_d", "Rockwell M"),
        ("shore_hardness_d", "HRM"),
        ("shore_hardness_d", "HRR"),
        ("shore_hardness_a", "Shore D"),
        ("shore_hardness_a", "HD"),
        ("shore_hardness_a", "Shore OO"),
        ("shore_hardness_a", "Rockwell"),
        ("shore_hardness_a", "HRM"),
        ("shore_hardness_a", "HRR"),
        ("surface_resistivity", "Ohm·cm"),
        ("surface_resistivity", "Ohm*cm"),
        ("surface_resistivity", "Ω·cm"),
        ("surface_resistivity", "Ohm·m"),
        ("surface_resistivity", "Ω·m"),
        ("surface_resistivity", "Ohm"),
        ("surface_resistivity", "Ω"),
    ],
)
def test_new_7_rejected_units(prop: str, bad_unit: str) -> None:
    with pytest.raises(UnsupportedUnitError):
        normalize_property_value(prop, "10", bad_unit)


@pytest.mark.parametrize(
    ("prop", "raw", "unit"),
    [
        ("unnotched_impact_kj_m2", "0", "kJ/m2"),
        ("unnotched_impact_kj_m2", "501", "kJ/m2"),
        ("unnotched_impact_j_m", "0", "J/m"),
        ("unnotched_impact_j_m", "5001", "J/m"),
        ("dielectric_strength", "0", "kV/mm"),
        ("dielectric_strength", "501", "kV/mm"),
        ("thermal_conductivity", "0", "W/(m*K)"),
        ("thermal_conductivity", "501", "W/(m*K)"),
        ("shore_hardness_d", "101", "Shore D"),
        ("shore_hardness_a", "-1", "Shore A"),
        ("surface_resistivity", "1e23", "Ohm/sq"),
    ],
)
def test_new_7_exclusive_and_upper_bounds(prop: str, raw: str, unit: str) -> None:
    res = normalize_property_value(prop, raw, unit)
    assert res.ok is False
    assert res.failure_code == "out_of_physical_bounds"


def test_intervals_endpoint_units_with_new_properties() -> None:
    assert parse_value_expression("10 kV/mm - 20 kV/mm").raw_lower == 10.0
    assert parse_value_expression("0.2 W/(m*K) to 0.5 W/(m*K)").raw_upper == 0.5
    assert parse_value_expression("50 Shore D - 60 Shore D").raw_lower == 50.0


# ---------------------------------------------------------------------------
# 3. Scientific anti-pollution gates in verifier.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("prop", "prop_raw", "std"),
    [
        ("unnotched_impact_kj_m2", "Charpy reverse notched impact", "ISO 179"),
        ("unnotched_impact_kj_m2", "反向缺口冲击强度", "ASTM D256-E"),
        ("unnotched_impact_j_m", "Izod impact", "ASTM D256 Method E"),
        ("unnotched_impact_j_m", "Izod impact", "ASTM D256E"),
        ("unnotched_impact_j_m", "Izod Reverse Notched", "D256-E"),
    ],
)
def test_unnotched_blocks_reverse_notched_with_exact_reason_code(
    prop: str, prop_raw: str, std: str
) -> None:
    unit = "kJ/m2" if prop.endswith("kj_m2") else "J/m"
    draft = _verify_table(prop, prop_raw, "40", unit, std=std)
    assert draft.review_status == "pending_review"
    assert "reverse_notched_impact_mismatch" in draft.reason_codes
    assert "notched_impact_mismatch" not in draft.reason_codes


def test_notched_blocks_astm_d256e_no_hyphen() -> None:
    draft = _verify_table("notched_impact_j_m", "Izod", "40", "J/m", std="ASTM D256E")
    assert draft.review_status == "pending_review"
    assert "unnotched_impact_mismatch" in draft.reason_codes


@pytest.mark.parametrize(
    ("prop", "prop_raw", "std"),
    [
        ("unnotched_impact_kj_m2", "Charpy notched impact", "ISO 179/1eA"),
        ("unnotched_impact_kj_m2", "Charpy impact", "ISO 179/1fA"),
        ("unnotched_impact_kj_m2", "Charpy impact", "ISO 179/2eA"),
        ("unnotched_impact_kj_m2", "缺口冲击强度", "ISO 179/2fA"),
        ("unnotched_impact_j_m", "Izod notched impact", "ASTM D256 Method A"),
    ],
)
def test_unnotched_blocks_notched_contamination(prop: str, prop_raw: str, std: str) -> None:
    unit = "kJ/m2" if prop.endswith("kj_m2") else "J/m"
    draft = _verify_table(prop, prop_raw, "12", unit, std=std)
    assert draft.review_status == "pending_review"
    assert "notched_impact_mismatch" in draft.reason_codes


@pytest.mark.parametrize(
    ("prop", "raw_val", "raw_unit"),
    [
        ("unnotched_impact_kj_m2", "NB", "kJ/m2"),
        ("unnotched_impact_kj_m2", "No Break", "kJ/m2"),
        ("unnotched_impact_kj_m2", "n/b", "kJ/m2"),
        ("unnotched_impact_kj_m2", "不断", "kJ/m2"),
        ("unnotched_impact_kj_m2", "N kJ/m^2", None),
        ("notched_impact_kj_m2", "NB", "kJ/m2"),
        ("notched_impact_j_m", "No Break", "J/m"),
        ("unnotched_impact_kj_m2", "N", "kJ/m2"),
    ],
)
def test_no_break_qualitative_never_forges_numeric_value(
    prop: str, raw_val: str, raw_unit: str | None
) -> None:
    draft = _verify_table(prop, "Unnotched Charpy impact", raw_val, raw_unit, std="ISO 179/1eU")
    assert draft.review_status == "pending_review"
    assert "no_break_qualitative" in draft.reason_codes
    assert draft.si_lower is None
    assert draft.si_upper is None


def test_dielectric_strength_requires_thickness_condition() -> None:
    missing = _verify_table(
        "dielectric_strength",
        "Dielectric strength",
        "28",
        "kV/mm",
        std="ASTM D149",
    )
    assert missing.review_status == "pending_review"
    assert "missing_mandatory_condition" in missing.reason_codes

    present = _verify_table(
        "dielectric_strength",
        "Dielectric strength (1.5 mm)",
        "28",
        "kV/mm",
        std="ASTM D149",
        thickness_mm=1.5,
    )
    assert present.review_status == "auto_approved"
    assert present.si_lower == pytest.approx(28.0)


def test_surface_resistivity_bare_ohm_context_gate() -> None:
    allowed = _verify_table(
        "surface_resistivity",
        "Surface resistivity",
        "1e15",
        "Ohm",
        std="IEC 62631-3-2",
    )
    assert allowed.review_status == "auto_approved"
    assert allowed.si_unit == "Ohm/sq"
    assert allowed.si_lower == pytest.approx(1e15)

    blocked_no_std = _verify_table(
        "surface_resistivity",
        "Electrical resistance",
        "1e15",
        "Ω",
        std="",
    )
    assert blocked_no_std.review_status == "pending_review"
    assert "unsupported_unit" in blocked_no_std.reason_codes

    blocked_volume = _verify_table(
        "surface_resistivity",
        "Surface and volume resistivity",
        "1e15",
        "Ohm",
        std="ASTM D257",
    )
    assert blocked_volume.review_status == "pending_review"
    assert "unsupported_unit" in blocked_volume.reason_codes

    # [M3] Ambiguous standards (IEC 60093 / ASTM D257) and volume-only IEC 62631-3-1 must block bare Ohm.
    for prop_raw, std in (
        ("Resistance", "IEC 60093"),
        ("Resistance", "ASTM D257"),
        ("Surface resistivity", "IEC 62631-3-1"),
    ):
        blocked = _verify_table("surface_resistivity", prop_raw, "1E15", "Ohm", std=std)
        assert blocked.review_status == "pending_review", f"Should block {prop_raw} / {std}"
        assert "unsupported_unit" in blocked.reason_codes


# ---------------------------------------------------------------------------
# 4. IN_PLANE / THROUGH_PLANE anisotropy & OpenAPI 12-path (v2.0) red line
# ---------------------------------------------------------------------------


def test_five_directions_across_contracts() -> None:
    assert {"MD", "TD", "ISO", "IN_PLANE", "THROUGH_PLANE"} == VALID_DIRECTIONS
    assert {"MD", "TD", "ISO", "IN_PLANE", "THROUGH_PLANE"} == _VALID_DIRECTIONS
    c_in = TestCondition(condition_direction="IN_PLANE")
    c_thr = TestCondition(condition_direction="THROUGH_PLANE")
    assert not conditions_equal(c_in, c_thr)
    assert conditions_equal(c_in, TestCondition(condition_direction="in_plane"))

    pred = PropertyPredicate(
        property_name_std="thermal_conductivity",
        comparator="gte",
        value_si=2.0,
        condition_direction="IN_PLANE",
    )
    assert pred.condition_direction == "IN_PLANE"
    req = ReviewDecisionRequest(action="edit_approve", condition_direction="THROUGH_PLANE")
    assert req.condition_direction == "THROUGH_PLANE"

    draft_in = _verify_table(
        "thermal_conductivity",
        "Thermal conductivity (in-plane)",
        "12.5",
        "W/(m*K)",
        std="ISO 22007-2",
        direction="IN_PLANE",
    )
    assert draft_in.review_status == "auto_approved"
    assert draft_in.condition_direction == "IN_PLANE"

    from polymer_kb.query.models import ConditionEcho

    assert _extract_direction(ConditionEcho(condition_direction="IN_PLANE")) == "IN_PLANE"
    assert _extract_direction(ConditionEcho(condition_direction="THROUGH_PLANE")) == "THROUGH_PLANE"


def test_openapi_remains_strictly_12_paths() -> None:
    with TestClient(create_app()) as client:
        resp = client.get("/openapi.json")
        assert resp.status_code == 200
        spec = resp.json()
        assert spec["info"]["version"] == "2.0.0"
        paths = spec["paths"]
        assert len(paths) == 12, f"Expected 12 OpenAPI paths, got {len(paths)}: {sorted(paths)}"


# ---------------------------------------------------------------------------
# 5. Router support for new 7 properties + v2_a_052 regression fix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "expected_prop", "expected_val"),
    [
        ("无缺口冲击强度 >= 80 kJ/m2 的 PA66 牌号", "unnotched_impact_kj_m2", 80.0),
        ("无缺口悬臂梁冲击强度 >= 400 J/m 的 PC 牌号", "unnotched_impact_j_m", 400.0),
        ("邵氏D硬度 >= 75 Shore D 的 PA66 牌号", "shore_hardness_d", 75.0),
        ("邵氏A硬度 <= 85 Shore A 的 TPU 牌号", "shore_hardness_a", 85.0),
        ("表面电阻率 >= 1e13 Ohm/sq 的 PEI 牌号", "surface_resistivity", 1e13),
        ("介电强度 >= 25 kV/mm 在 1.5 mm 厚度下", "dielectric_strength", 25.0),
        ("面内导热系数 >= 5 W/(m*K) 的 PA66 牌号", "thermal_conductivity", 5.0),
    ],
)
def test_router_parses_new_7_properties(
    query: str, expected_prop: str, expected_val: float
) -> None:
    decision = route_query(query)
    assert decision.mode == "A"
    parsed = parse_structured_query(query)
    pred = parsed.predicates[0]
    assert pred.property_name_std == expected_prop
    assert pred.value_si == pytest.approx(expected_val, rel=1e-6)
    if expected_prop == "dielectric_strength":
        assert pred.condition_thickness_mm == pytest.approx(1.5)
    if expected_prop == "thermal_conductivity":
        assert pred.condition_direction == "IN_PLANE"


def test_v2_a_052_project_code_not_misread_as_grade() -> None:
    query = "筛选项目 pa66_fr_demo 中缺口冲击强度 >= 10 kJ/m2 且阻燃等级 V-0 的实验"
    parsed: MultiPropertyFilterQuery = parse_structured_query(
        query,
        caller_scope_filter="project:pa66_fr_demo",
    )
    assert parsed.grade is None
    assert parsed.grades is None
    assert parsed.caller_scope_filter == "project:pa66_fr_demo"

    # Also excluded via explicit English "project <code>" context.
    assert (
        _find_grades("Filter project pa66_fr_demo with UL94 V-0", None) == []
    )
    # Also excluded when caller_scope_filter="project:<code>" without prefix word.
    assert (
        _find_grades(
            "pa66_fr_demo notched impact >= 10 kJ/m2",
            None,
            caller_scope_filter="project:pa66_fr_demo",
        )
        == []
    )
    # EXP:<code>:<run> remains untouched and recognized!
    exp_grades = _find_grades(
        "EXP:pa66_fr_demo:Run-03 notched impact >= 10 kJ/m2",
        None,
        caller_scope_filter="project:pa66_fr_demo",
    )
    assert any(
        "run-03" in g.casefold() or "exp:pa66_fr_demo:run-03" in g.casefold()
        for g in exp_grades
    )

    # [M6] 'project' must not trigger _brand_spans, and _alias_spans must respect project context & scope.
    assert (
        _find_grades(
            "project EXP01 tensile strength > 80 MPa",
            {"EXP01": "EXP01"},
            caller_scope_filter="project:EXP01",
        )
        == []
    )
    assert (
        _find_grades(
            "project pa66_fr_demo 拉伸强度",
            {"pa66_fr_demo": "pa66_fr_demo"},
            caller_scope_filter="project:pa66_fr_demo",
        )
        == []
    )
    assert (
        _find_grades(
            "项目 pa66_fr_demo 拉伸强度 > 100 MPa",
            {"pa66_fr_demo": "pa66_fr_demo"},
        )
        == []
    )
