"""Polymer-KB v1.0 Stage B Slice B1 tests:
- KB-03 live-DB cleanup upgrade (auto_approved + wt% / % H@L regex)
- 4 new commercial property fixes (density, thermal_conductivity, surface_resistivity, LaTeX N/B)
- 3 isolated TDS pipeline integrations (dual_state_slash_values, adhesive_mix_cure_scope, plaintext KV)
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self

import pytest

from polymer_kb.clients.dashscope import DashScopeError
from polymer_kb.domain.properties import PROPERTY_VOCABULARY, normalize_property_value
from polymer_kb.ingestion.block_builder import ParsedBlockDraft, build_parsed_blocks
from polymer_kb.ingestion.extractor import (
    ExtractedPropertyCandidate,
    _chunk_block,
    _parse_candidates,
    _split_dual_state_candidates,
)
from polymer_kb.ingestion.grade_resolver import DocumentGradeContext, GradeStore
from polymer_kb.ingestion.pipeline import DocumentMetadata, _extract_documents_blocks
from polymer_kb.ingestion.tds_layout_adapters import (
    AdhesiveMixCureScopeAdapter,
    apply_tds_stage_a,
    apply_tds_stage_b,
    extract_tds_plaintext_kv_tables,
)
from polymer_kb.ingestion.verifier import verify_extracted_candidate

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
CACHE_ROOT = ROOT / "data" / "parsed_cache"

_FLAGSHIP_SHAS = {
    "zytel_fr50": "aa29239980edfd0a9481ebe7fbe62f0b224d158e2ba88b9d7c74e2fc6b64d221",
    "ly556_xb3473": "b1f74d2f04874963904cf8d3c6144a947ccefbf51fdefb29c2b09e74c7dc4924",
    "araldite_2014_1": "50ec4969eca615808a8a92b6c81689b0854f7acee1ee64dad381a11865ea5520",
}


def _load_cleanup_module() -> Any:
    path = SCRIPTS_DIR / "cleanup_commercial_legacy_rows.py"
    spec = importlib.util.spec_from_file_location("_v1b1_cleanup", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_cached_content_list(name: str) -> list[dict[str, Any]]:
    sha = _FLAGSHIP_SHAS[name]
    sha_dir = CACHE_ROOT / sha
    if not sha_dir.exists():
        pytest.skip(f"parsed_cache missing for {name}")
    for p in sha_dir.rglob("*content_list*.json"):
        if "model" not in p.name:
            return json.loads(p.read_text(encoding="utf-8"))
    pytest.skip(f"content_list json missing for {name}")


def _grade_ctx(canonical: str = "Zytel 70G33L", family: str = "PA66") -> tuple[DocumentGradeContext, GradeStore]:
    store = GradeStore()
    store.register_grade(grade_id="grade-1", canonical_grade=canonical, polymer_family=family)
    ctx = DocumentGradeContext(
        primary_grade_id="grade-1",
        primary_canonical_grade=canonical,
        is_single_grade_table=True,
        polymer_family=family,
    )
    return ctx, store


class _FakeConn:
    def __init__(self, handler: Any) -> None:
        self._handler = handler

    def cursor(self) -> Any:
        conn = self

        class _Cur:
            def __init__(self) -> None:
                self._rows: list[Any] = []

            def __enter__(self) -> Self:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def execute(self, sql: str, params: Any = None) -> None:
                self._rows = list(conn._handler(sql, params))

            def fetchall(self) -> list[Any]:
                return list(self._rows)

            def fetchone(self) -> Any:
                return self._rows[0] if self._rows else None

        return _Cur()


# ---------------------------------------------------------------------------
# 1. cleanup_commercial_legacy_rows.py: auto_approved + expanded regex
# ---------------------------------------------------------------------------


def test_cleanup_dirty_grade_regex_and_auto_approved_discovery() -> None:
    cleanup_mod = _load_cleanup_module()
    pat = re.compile(cleanup_mod.DEFAULT_DIRTY_GRADE_REGEX, re.IGNORECASE)

    for dirty in ("20 wt%", "30 wt%", "40 wt%", "25.5 wt.%", "% H@L UPR-2", "% H@L UPR-4", "% H@L UPR-6"):
        assert pat.search(dirty), f"Expected dirty grade match for {dirty!r}"
    for clean in ("PA6 + 30 wt.% rAF", "Zytel 70G33L", "PA66 GF30", "VICTREX PEEK 450G"):
        assert not pat.search(clean), f"False positive dirty grade match for {clean!r}"

    rows = [
        {
            "prop_id": "p_20",
            "doc_id": "d_paper",
            "grade_id": "g_20",
            "canonical_grade": "20 wt%",
            "property_name_std": "tensile_strength",
            "review_status": "auto_approved",
            "verifier_report_json": None,
            "queue_reason_code": None,
        },
        {
            "prop_id": "p_30",
            "doc_id": "d_paper",
            "grade_id": "g_30",
            "canonical_grade": "30 wt%",
            "property_name_std": "tensile_strength",
            "review_status": "auto_approved",
            "verifier_report_json": None,
            "queue_reason_code": None,
        },
        {
            "prop_id": "p_40",
            "doc_id": "d_paper",
            "grade_id": "g_40",
            "canonical_grade": "40 wt%",
            "property_name_std": "tensile_strength",
            "review_status": "auto_approved",
            "verifier_report_json": None,
            "queue_reason_code": None,
        },
        {
            "prop_id": "p_hal",
            "doc_id": "d_paper",
            "grade_id": "g_hal",
            "canonical_grade": "% H@L UPR-2",
            "property_name_std": "density",
            "review_status": "auto_approved",
            "verifier_report_json": None,
            "queue_reason_code": None,
        },
        {
            "prop_id": "p_legit_comp",
            "doc_id": "d_paper2",
            "grade_id": "g_comp",
            "canonical_grade": "PA6 + 30 wt.% rAF",
            "property_name_std": "tensile_strength",
            "review_status": "auto_approved",
            "verifier_report_json": None,
            "queue_reason_code": None,
        },
        {
            "prop_id": "p_legit_comm",
            "doc_id": "d_tds",
            "grade_id": "g_comm",
            "canonical_grade": "Zytel 70G33L",
            "property_name_std": "density",
            "review_status": "approved",
            "verifier_report_json": None,
            "queue_reason_code": None,
        },
    ]
    executed_sql: list[str] = []

    def _handler(sql: str, _params: Any) -> list[dict[str, Any]]:
        executed_sql.append(sql)
        if "FROM material_properties mp" in sql:
            return [dict(r) for r in rows if r["review_status"] in ("approved", "auto_approved")]
        if "FROM material_grades" in sql:
            return [
                {"grade_id": r["grade_id"], "canonical_grade": r["canonical_grade"], "polymer_family": "PA66"}
                for r in rows
            ]
        return []

    conn = _FakeConn(_handler)
    targets, dirty_grades = cleanup_mod.discover_legacy_targets(conn)
    assert any("IN ('approved', 'auto_approved')" in s for s in executed_sql)
    assert sorted(t["prop_id"] for t in targets) == ["p_20", "p_30", "p_40", "p_hal"]
    assert sorted(g["grade_id"] for g in dirty_grades) == ["g_20", "g_30", "g_40", "g_hal"]

    # [m6] condition_state_header_mismatch applies ONLY to 'approved', NOT 'auto_approved'.
    mismatch_rows = [
        {
            "prop_id": "p_app_mm",
            "doc_id": "d1",
            "grade_id": "g_ok",
            "canonical_grade": "Zytel 70G33L",
            "property_name_std": "tensile_strength",
            "review_status": "approved",
            "verifier_report_json": {"reason_codes": ["condition_state_header_mismatch"]},
            "queue_reason_code": None,
        },
        {
            "prop_id": "p_auto_mm",
            "doc_id": "d2",
            "grade_id": "g_ok",
            "canonical_grade": "Zytel 70G33L",
            "property_name_std": "tensile_strength",
            "review_status": "auto_approved",
            "verifier_report_json": {"reason_codes": ["condition_state_header_mismatch"]},
            "queue_reason_code": "condition_state_header_mismatch",
        },
    ]

    def _mm_handler(sql: str, _params: Any) -> list[dict[str, Any]]:
        if "FROM material_properties mp" in sql:
            return [dict(r) for r in mismatch_rows]
        if "FROM material_grades" in sql:
            return [{"grade_id": "g_ok", "canonical_grade": "Zytel 70G33L", "polymer_family": "PA66"}]
        return []

    mm_targets, _ = cleanup_mod.discover_legacy_targets(_FakeConn(_mm_handler))
    assert [t["prop_id"] for t in mm_targets] == ["p_app_mm"]


# ---------------------------------------------------------------------------
# 2. New 7 commercial property fixes (total vocabulary remains 33)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("unit", ["g cm-3", "g·cm-3", "g/cm³", "g·cm⁻³"])
def test_density_new_unit_aliases(unit: str) -> None:
    assert len(PROPERTY_VOCABULARY) == 33
    res = normalize_property_value("density", "1.32", unit)
    assert res.ok is True
    assert res.si_unit == "g/cm3"
    assert res.si_lower == pytest.approx(1.32)
    res_trail = normalize_property_value("density", f"1.32 {unit}", unit)
    assert res_trail.ok is True
    assert res_trail.si_lower == pytest.approx(1.32)


@pytest.mark.parametrize("unit", ["W/(m K)", "W/(m*K)", "W/mK", "W/(m·K)"])
def test_thermal_conductivity_new_unit_aliases(unit: str) -> None:
    res = normalize_property_value("thermal_conductivity", "0.25", unit)
    assert res.ok is True
    assert res.si_unit == "W/(m*K)"
    assert res.si_lower == pytest.approx(0.25)


def test_modulus_gpa_converts_and_4_mpa_rejected() -> None:
    ok_res = normalize_property_value("tensile_modulus", "4.0", "GPa")
    assert ok_res.ok is True
    assert ok_res.si_unit == "MPa"
    assert ok_res.si_lower == pytest.approx(4000.0)

    bad_res = normalize_property_value("tensile_modulus", "4.0", "MPa")
    assert bad_res.ok is False
    assert bad_res.failure_code == "out_of_physical_bounds"


@pytest.mark.parametrize(
    ("raw_val", "raw_unit", "expect_rel", "expect_lower", "expect_upper"),
    [
        ("1E12 Ohm", "Ohm", "exact", 1e12, 1e12),
        (">1E15 Ohm", "Ohm", "gt", 1e15, None),
        ("1E12 Ω", "Ω", "exact", 1e12, 1e12),
        ("1E12 Ohm - 1E14 Ohm", "Ohm", "range_closed", 1e12, 1e14),
    ],
)
def test_surface_resistivity_bare_ohm_strips_original_unit_before_si_rename(
    raw_val: str,
    raw_unit: str,
    expect_rel: str,
    expect_lower: float,
    expect_upper: float | None,
) -> None:
    ctx, store = _grade_ctx()
    grid = {
        "has_valid_header": True,
        "header_row_count": 1,
        "num_rows": 2,
        "num_cols": 3,
        "footnote_map": {},
        "cells": [
            [
                {"text": "Property", "row_headers": [], "col_headers": []},
                {"text": "Zytel 70G33L", "row_headers": [], "col_headers": []},
                {"text": "Test Method", "row_headers": [], "col_headers": []},
            ],
            [
                {"text": "Surface resistivity", "row_headers": ["Surface resistivity"], "col_headers": ["Property"]},
                {"text": raw_val, "row_headers": ["Surface resistivity"], "col_headers": ["Zytel 70G33L"]},
                {"text": "IEC 62631-3-2", "row_headers": ["Surface resistivity"], "col_headers": ["Test Method"]},
            ],
        ],
    }
    blk = ParsedBlockDraft(
        doc_id="d1",
        block_id="b1",
        parser_run_id="r1",
        page_no=1,
        reading_order_idx=0,
        block_type="table",
        content_text=raw_val,
        content_hash="h" * 64,
        table_grid_json=grid,
    )
    cand = ExtractedPropertyCandidate(
        property_name_std="surface_resistivity",
        property_name_raw="Surface resistivity",
        raw_value_str=raw_val,
        raw_unit=raw_unit,
        test_standard_raw="IEC 62631-3-2",
        source_row_idx=1,
        source_col_idx=1,
    )
    draft = verify_extracted_candidate(cand, blk, ctx, store, doc_type="TDS")
    assert "invalid_interval" not in draft.reason_codes
    assert draft.review_status == "auto_approved"
    assert draft.si_unit == "Ohm/sq"
    assert draft.value_relation == expect_rel
    assert draft.si_lower == pytest.approx(expect_lower)
    assert draft.si_upper == (pytest.approx(expect_upper) if expect_upper is not None else None)


def test_surface_resistivity_bare_ohm_rejected_in_volume_context() -> None:
    ctx, store = _grade_ctx()
    grid = {
        "has_valid_header": True,
        "header_row_count": 1,
        "num_rows": 2,
        "num_cols": 3,
        "footnote_map": {},
        "cells": [
            [
                {"text": "Property", "row_headers": [], "col_headers": []},
                {"text": "Zytel 70G33L", "row_headers": [], "col_headers": []},
                {"text": "Test Method", "row_headers": [], "col_headers": []},
            ],
            [
                {"text": "Volume resistivity", "row_headers": ["Volume resistivity"], "col_headers": ["Property"]},
                {"text": "1E12 Ohm", "row_headers": ["Volume resistivity"], "col_headers": ["Zytel 70G33L"]},
                {"text": "IEC 62631-3-1", "row_headers": ["Volume resistivity"], "col_headers": ["Test Method"]},
            ],
        ],
    }
    blk = ParsedBlockDraft(
        doc_id="d1",
        block_id="b1",
        parser_run_id="r1",
        page_no=1,
        reading_order_idx=0,
        block_type="table",
        content_text="1E12 Ohm",
        content_hash="h" * 64,
        table_grid_json=grid,
    )
    cand = ExtractedPropertyCandidate(
        property_name_std="surface_resistivity",
        raw_value_str="1E12 Ohm",
        raw_unit="Ohm",
        source_row_idx=1,
        source_col_idx=1,
    )
    draft = verify_extracted_candidate(cand, blk, ctx, store, doc_type="TDS")
    assert draft.review_status == "pending_review"
    assert "unsupported_unit" in draft.reason_codes


@pytest.mark.parametrize(
    ("raw_val", "raw_unit"),
    [
        ("N $kJ/m^2$", "kJ/m2"),
        ("N $J/m$", "J/m"),
        (r"N $\text{kJ/m}^2$", "kJ/m2"),
        (r"N $\mathrm{kJ\,m^{-2}}$", "kJ/m2"),
    ],
)
def test_no_break_latex_n_unit_triggers_without_false_positive(raw_val: str, raw_unit: str) -> None:
    ctx, store = _grade_ctx()
    prop = "notched_impact_j_m" if raw_unit == "J/m" else "notched_impact_kj_m2"
    blk = ParsedBlockDraft(
        doc_id="d1",
        block_id="b1",
        parser_run_id="r1",
        page_no=1,
        reading_order_idx=0,
        block_type="text",
        content_text=raw_val,
        content_hash="h" * 64,
    )
    cand = ExtractedPropertyCandidate(
        property_name_std=prop,
        raw_value_str=raw_val,
        raw_unit=raw_unit,
    )
    draft = verify_extracted_candidate(cand, blk, ctx, store, doc_type="TDS")
    assert draft.review_status == "pending_review"
    assert "no_break_qualitative" in draft.reason_codes

    # Normal numeric value must NOT trigger no_break_qualitative
    num_blk = ParsedBlockDraft(
        doc_id="d1",
        block_id="b2",
        parser_run_id="r1",
        page_no=1,
        reading_order_idx=1,
        block_type="text",
        content_text="15 kJ/m2",
        content_hash="i" * 64,
    )
    num_cand = ExtractedPropertyCandidate(
        property_name_std="notched_impact_kj_m2",
        raw_value_str="15",
        raw_unit="kJ/m2",
    )
    num_draft = verify_extracted_candidate(num_cand, num_blk, ctx, store, doc_type="TDS")
    assert "no_break_qualitative" not in num_draft.reason_codes
    assert num_draft.review_status == "auto_approved"


# ---------------------------------------------------------------------------
# 3. dual_state_slash_values: split + verifier + OCR suspect guard
# ---------------------------------------------------------------------------


def test_dual_state_slash_split_and_ocr_suspect_guard() -> None:
    ctx, store = _grade_ctx(canonical="Zytel FR50", family="PA66")
    grid = {
        "has_valid_header": True,
        "header_row_count": 1,
        "num_rows": 3,
        "num_cols": 3,
        "footnote_map": {},
        "dual_state_slash_values": [
            {"row_idx": 1, "col_idx": 1, "raw": "10000/8000", "dry": "10000", "cond": "8000", "is_ocr_suspect": False},
            {"row_idx": 2, "col_idx": 1, "raw": ".5E12/1E10", "dry": ".5E12", "cond": "1E10", "is_ocr_suspect": True},
        ],
        "cells": [
            [
                {"text": "Property", "row_headers": [], "col_headers": []},
                {"text": "Value (dry/cond.)", "row_headers": [], "col_headers": []},
                {"text": "Unit", "row_headers": [], "col_headers": []},
            ],
            [
                {"text": "Tensile modulus", "row_headers": ["Tensile modulus"], "col_headers": ["Property"]},
                {
                    "text": "10000/8000",
                    "row_headers": ["Tensile modulus"],
                    "col_headers": ["Value (dry/cond.)"],
                    "dual_state": {"raw": "10000/8000", "dry": "10000", "cond": "8000", "is_ocr_suspect": False},
                },
                {"text": "MPa", "row_headers": ["Tensile modulus"], "col_headers": ["Unit"]},
            ],
            [
                {"text": "Volume resistivity", "row_headers": ["Volume resistivity"], "col_headers": ["Property"]},
                {
                    "text": ".5E12/1E10",
                    "row_headers": ["Volume resistivity"],
                    "col_headers": ["Value (dry/cond.)"],
                    "dual_state": {"raw": ".5E12/1E10", "dry": ".5E12", "cond": "1E10", "is_ocr_suspect": True},
                },
                {"text": "Ohm*cm", "row_headers": ["Volume resistivity"], "col_headers": ["Unit"]},
            ],
        ],
    }
    blk = ParsedBlockDraft(
        doc_id="d_fr50",
        block_id="b_fr50",
        parser_run_id="r1",
        page_no=1,
        reading_order_idx=0,
        block_type="table",
        content_text="Tensile modulus | 10000/8000 | MPa",
        content_hash="j" * 64,
        table_grid_json=grid,
    )
    merged = ExtractedPropertyCandidate(
        property_name_std="tensile_modulus",
        property_name_raw="Tensile modulus",
        raw_value_str="10000/8000",
        raw_unit="MPa",
        condition_state="unspecified",
        source_row_idx=1,
        source_col_idx=1,
    )
    suspect = ExtractedPropertyCandidate(
        property_name_std="volume_resistivity",
        raw_value_str=".5E12/1E10",
        raw_unit="Ohm*cm",
        condition_state="unspecified",
        source_row_idx=2,
        source_col_idx=1,
    )
    split_out = _split_dual_state_candidates([merged, suspect], blk)
    assert len(split_out) == 3  # 2 split rows for row 1 + untouched suspect row 2
    dry_c, cond_c, sus_c = split_out
    assert (dry_c.condition_state, dry_c.raw_value_str, dry_c.dual_state_split) == ("dry", "10000", "dry")
    assert (cond_c.condition_state, cond_c.raw_value_str, cond_c.dual_state_split) == ("conditioned", "8000", "conditioned")
    assert sus_c.raw_value_str == ".5E12/1E10"

    d_dry = verify_extracted_candidate(dry_c, blk, ctx, store, doc_type="TDS")
    d_cond = verify_extracted_candidate(cond_c, blk, ctx, store, doc_type="TDS")
    d_sus = verify_extracted_candidate(sus_c, blk, ctx, store, doc_type="TDS")
    assert d_dry.review_status == "auto_approved"
    assert d_dry.condition_state == "dry"
    assert d_dry.si_lower == pytest.approx(10000.0)
    assert "condition_state_header_mismatch" not in d_dry.reason_codes
    assert d_cond.review_status == "auto_approved"
    assert d_cond.condition_state == "conditioned"
    assert d_cond.si_lower == pytest.approx(8000.0)
    assert d_sus.review_status == "pending_review"
    assert "dual_state_ocr_suspect" in d_sus.reason_codes

    # Single-side slash ("0.3/-") emits only the populated dry side; LaTeX "$24^{[4]}/22$" verifies cleanly.
    grid2 = {
        "has_valid_header": True,
        "header_row_count": 1,
        "num_rows": 3,
        "num_cols": 3,
        "footnote_map": {},
        "dual_state_slash_values": [
            {"row_idx": 1, "col_idx": 1, "raw": "0.3/-", "dry": "0.3", "cond": "-", "is_ocr_suspect": False},
            {"row_idx": 2, "col_idx": 1, "raw": "$24^{[4]}/22$", "dry": "24", "cond": "22", "is_ocr_suspect": False},
        ],
        "cells": [
            [
                {"text": "Property", "row_headers": [], "col_headers": []},
                {"text": "Value (dry/cond.)", "row_headers": [], "col_headers": []},
                {"text": "Unit", "row_headers": [], "col_headers": []},
            ],
            [
                {"text": "Mold shrinkage", "row_headers": ["Mold shrinkage"], "col_headers": ["Property"]},
                {
                    "text": "0.3/-",
                    "row_headers": ["Mold shrinkage"],
                    "col_headers": ["Value (dry/cond.)"],
                    "dual_state": {"raw": "0.3/-", "dry": "0.3", "cond": "-", "is_ocr_suspect": False},
                },
                {"text": "%", "row_headers": ["Mold shrinkage"], "col_headers": ["Unit"]},
            ],
            [
                {"text": "Dielectric strength", "row_headers": ["Dielectric strength"], "col_headers": ["Property"]},
                {
                    "text": "$24^{[4]}/22$",
                    "row_headers": ["Dielectric strength"],
                    "col_headers": ["Value (dry/cond.)"],
                    "dual_state": {"raw": "$24^{[4]}/22$", "dry": "24", "cond": "22", "is_ocr_suspect": False},
                },
                {"text": "kV/mm", "row_headers": ["Dielectric strength"], "col_headers": ["Unit"]},
            ],
        ],
    }
    blk2 = ParsedBlockDraft(
        doc_id="d_fr50",
        block_id="b_fr50_2",
        parser_run_id="r1",
        page_no=2,
        reading_order_idx=1,
        block_type="table",
        content_text="0.3/- | $24^{[4]}/22$",
        content_hash="n" * 64,
        table_grid_json=grid2,
    )
    split2 = _split_dual_state_candidates(
        [
            ExtractedPropertyCandidate(
                property_name_std="mold_shrinkage",
                raw_value_str="0.3/-",
                raw_unit="%",
                condition_state="unspecified",
                source_row_idx=1,
                source_col_idx=1,
            ),
            ExtractedPropertyCandidate(
                property_name_std="dielectric_strength",
                raw_value_str="$24^{[4]}/22$",
                raw_unit="kV/mm",
                condition_state="unspecified",
                condition_thickness_mm=1.0,
                source_row_idx=2,
                source_col_idx=1,
            ),
        ],
        blk2,
    )
    assert [(c.property_name_std, c.condition_state, c.raw_value_str) for c in split2] == [
        ("mold_shrinkage", "dry", "0.3"),
        ("dielectric_strength", "dry", "24"),
        ("dielectric_strength", "conditioned", "22"),
    ]
    d_latex_dry = verify_extracted_candidate(split2[1], blk2, ctx, store, doc_type="TDS")
    assert "cell_value_mismatch" not in d_latex_dry.reason_codes
    assert "condition_state_header_mismatch" not in d_latex_dry.reason_codes


# ---------------------------------------------------------------------------
# 4. adhesive_mix_cure_scope: explicit provenance whitelist only
# ---------------------------------------------------------------------------


def test_adhesive_mix_cure_scope_whitelist_strictly_scoped() -> None:
    ctx, store = _grade_ctx(canonical="Araldite LY556", family="EPOXY")
    mix_blk = ParsedBlockDraft(
        doc_id="d_ly",
        block_id="b_mix",
        parser_run_id="r1",
        page_no=1,
        reading_order_idx=0,
        block_type="table",
        content_text="Mix ratio",
        content_hash="k" * 64,
        table_grid_json={
            "has_valid_header": True,
            "header_row_count": 1,
            "num_rows": 3,
            "num_cols": 2,
            "cells": [
                [{"text": "Components", "row_headers": [], "col_headers": []}, {"text": "Parts by weight", "row_headers": [], "col_headers": []}],
                [{"text": "Araldite LY 556", "row_headers": [], "col_headers": ["Components"]}, {"text": "100", "row_headers": [], "col_headers": ["Parts by weight"]}],
                [{"text": "Hardener XB 3473", "row_headers": [], "col_headers": ["Components"]}, {"text": "23", "row_headers": [], "col_headers": ["Parts by weight"]}],
            ],
        },
    )
    prop_blk = ParsedBlockDraft(
        doc_id="d_ly",
        block_id="b_prop",
        parser_run_id="r1",
        page_no=2,
        reading_order_idx=1,
        block_type="table",
        caption="Properties of the cured, neat formulation",
        content_text="Tensile strength",
        content_hash="l" * 64,
        table_grid_json={
            "has_valid_header": True,
            "header_row_count": 1,
            "num_rows": 3,
            "num_cols": 3,
            "footnote_map": {},
            "cells": [
                [
                    {"text": "Property", "row_headers": [], "col_headers": []},
                    {"text": "Value", "row_headers": [], "col_headers": []},
                    {"text": "Unit", "row_headers": [], "col_headers": []},
                ],
                [
                    {"text": "Cure:", "row_headers": [], "col_headers": ["Property"]},
                    {"text": "4 h 80°C + 4 h 160°C", "row_headers": [], "col_headers": ["Value"]},
                    {"text": "", "row_headers": [], "col_headers": ["Unit"]},
                ],
                [
                    {"text": "Tensile strength", "row_headers": ["Tensile strength"], "col_headers": ["Property"]},
                    {"text": "75", "row_headers": ["Tensile strength"], "col_headers": ["Value"]},
                    {"text": "MPa", "row_headers": ["Tensile strength"], "col_headers": ["Unit"]},
                ],
            ],
        },
    )
    apply_tds_stage_b([mix_blk, prop_blk], doc_id="d_ly", doc_type="TDS", adapters=(AdhesiveMixCureScopeAdapter(),))
    assert prop_blk.table_grid_json["cells"][2][1]["row_condition_context"]["adapter"] == "adhesive_mix_cure_scope"

    cand = ExtractedPropertyCandidate(
        property_name_std="tensile_strength",
        raw_value_str="75",
        raw_unit="MPa",
        condition_temp_c=80.0,
        source_row_idx=2,
        source_col_idx=1,
    )
    draft_ok = verify_extracted_candidate(cand, prop_blk, ctx, store, doc_type="TDS")
    assert "ungrounded_condition" not in draft_ok.reason_codes
    assert draft_ok.condition_provenance_json.get("condition_temp_c") == "adhesive_cure_schedule"

    # Without explicit adapter provenance, identical row_condition_context MUST stay ungrounded!
    plain_grid = json.loads(json.dumps(prop_blk.table_grid_json))
    plain_grid["cells"][2][1]["row_condition_context"].pop("adapter")
    for entry in plain_grid.get("row_condition_contexts") or []:
        entry.pop("adapter", None)
    plain_blk = ParsedBlockDraft(
        doc_id="d_ly",
        block_id="b_plain",
        parser_run_id="r1",
        page_no=2,
        reading_order_idx=2,
        block_type="table",
        caption="Properties",
        content_text="Tensile strength",
        content_hash="m" * 64,
        table_grid_json=plain_grid,
    )
    draft_blocked = verify_extracted_candidate(cand, plain_blk, ctx, store, doc_type="TDS")
    assert "ungrounded_condition" in draft_blocked.reason_codes
    assert draft_blocked.review_status == "pending_review"


# ---------------------------------------------------------------------------
# 5. plaintext KV: active_cure reset, real block_id, pipeline wiring
# ---------------------------------------------------------------------------


def test_plaintext_kv_active_cure_reset_and_real_block_anchor() -> None:
    blocks = [
        ParsedBlockDraft(
            doc_id="d_kv",
            block_id="blk_cure",
            parser_run_id="r1",
            page_no=1,
            reading_order_idx=0,
            block_type="text",
            content_text="Flexural Properties (ISO 178) Cure: 16 hours / 40°C",
            content_hash="1" * 64,
        ),
        ParsedBlockDraft(
            doc_id="d_kv",
            block_id="blk_lbl1",
            parser_run_id="r1",
            page_no=1,
            reading_order_idx=1,
            block_type="text",
            content_text="Flexural Strength",
            content_hash="2" * 64,
        ),
        ParsedBlockDraft(
            doc_id="d_kv",
            block_id="blk_val1",
            parser_run_id="r1",
            page_no=1,
            reading_order_idx=2,
            block_type="text",
            content_text="61 MPa",
            content_hash="3" * 64,
        ),
        ParsedBlockDraft(
            doc_id="d_kv",
            block_id="blk_hdr",
            parser_run_id="r1",
            page_no=2,
            reading_order_idx=3,
            block_type="heading",
            content_text="Storage",
            content_hash="4" * 64,
        ),
        ParsedBlockDraft(
            doc_id="d_kv",
            block_id="blk_lbl2",
            parser_run_id="r1",
            page_no=2,
            reading_order_idx=4,
            block_type="text",
            content_text="Tensile strength (ISO 527)",
            content_hash="5" * 64,
        ),
        ParsedBlockDraft(
            doc_id="d_kv",
            block_id="blk_val2",
            parser_run_id="r1",
            page_no=2,
            reading_order_idx=5,
            block_type="text",
            content_text="26 MPa",
            content_hash="6" * 64,
        ),
    ]
    kvs = extract_tds_plaintext_kv_tables(blocks, doc_id="d_kv", doc_type="TDS")
    assert len(kvs) == 1
    rows = kvs[0]["rows"]
    assert len(rows) == 2
    assert rows[0]["value_block_id"] == "blk_val1"
    assert rows[0]["label_block_id"] == "blk_lbl1"
    assert rows[0]["label_text"] == "Flexural Strength"
    assert rows[0]["cure_schedule"] is not None
    # active_cure MUST have been reset at Storage heading!
    assert rows[1]["value_block_id"] == "blk_val2"
    assert rows[1]["cure_schedule"] is None

    # Numeric value check must stay anchored to the REAL value block, not label text!
    ctx, store = _grade_ctx(canonical="Araldite 2014/1", family="EPOXY")
    good_cand = ExtractedPropertyCandidate(
        property_name_std="tensile_strength",
        raw_value_str="26",
        raw_unit="MPa",
        test_standard_raw="ISO 527",
        plaintext_kv_label_text="Tensile strength (ISO 527)",
        plaintext_kv_label_block_id="blk_lbl2",
    )
    good_draft = verify_extracted_candidate(good_cand, blocks[5], ctx, store, doc_type="TDS")
    assert good_draft.block_id == "blk_val2"
    assert good_draft.review_status == "auto_approved"

    bad_cand = good_cand.model_copy(update={"raw_value_str": "527"})  # present only in label!
    bad_draft = verify_extracted_candidate(bad_cand, blocks[5], ctx, store, doc_type="TDS")
    assert "cell_value_mismatch" in bad_draft.reason_codes
    assert bad_draft.review_status == "pending_review"


def test_pipeline_wires_plaintext_kv_without_virtual_blocks() -> None:
    blocks = [
        ParsedBlockDraft(
            doc_id="d_kv_pipe",
            block_id="lbl_real",
            parser_run_id="r1",
            page_no=1,
            reading_order_idx=0,
            block_type="text",
            content_text="Flexural Strength",
            content_hash="a" * 64,
        ),
        ParsedBlockDraft(
            doc_id="d_kv_pipe",
            block_id="val_real",
            parser_run_id="r1",
            page_no=1,
            reading_order_idx=1,
            block_type="text",
            content_text="61 MPa",
            content_hash="b" * 64,
        ),
    ]
    _, store = _grade_ctx(canonical="Araldite 2014/1", family="EPOXY")
    meta = DocumentMetadata(
        doc_id="d_kv_pipe",
        doc_type="TDS",
        polymer_family="EPOXY",
        primary_canonical_grade="Araldite 2014/1",
    )

    class _FakeDashScope:
        def extract_structured(self, **kwargs: Any) -> Any:
            return SimpleNamespace(
                parsed_json={
                    "candidates": [
                        {
                            "property_name_std": "flexural_strength",
                            "raw_value_str": "61",
                            "raw_unit": "MPa",
                        }
                    ]
                },
                content="",
                from_cache=False,
                cache_key="ck",
                finish_reason="stop",
                usage={},
            )

    drafts, extracted, candidates, _ = _extract_documents_blocks(
        blocks,
        store,
        meta,
        "grade-1",
        _FakeDashScope(),  # type: ignore[arg-type]
        extract_text_blocks="none",  # force KV path to exercise wiring
        model_id="qwen-plus",
        prompt_version="ext-v2",
        schema_version="mp-v2",
    )
    assert [b.block_id for b in blocks] == ["lbl_real", "val_real"]
    assert extracted == 1
    assert candidates == 1
    assert len(drafts) == 1
    assert drafts[0].block_id == "val_real"
    assert drafts[0].review_status == "auto_approved"


# ---------------------------------------------------------------------------
# 6. Offline real-cache checks (gracefully skipped when cache absent)
# ---------------------------------------------------------------------------


def test_real_cache_tds_pipelines_smoke() -> None:
    cl_z = _load_cached_content_list("zytel_fr50")
    blocks_z = build_parsed_blocks("doc_z", "r1", cl_z, doc_type="TDS")
    apply_tds_stage_a(blocks_z, doc_id="doc_z", doc_type="TDS")
    assert any((b.table_grid_json or {}).get("dual_state_slash_values") for b in blocks_z)

    cl_l = _load_cached_content_list("ly556_xb3473")
    blocks_l = build_parsed_blocks("doc_l", "r1", cl_l, doc_type="TDS")
    apply_tds_stage_b(blocks_l, doc_id="doc_l", doc_type="TDS")
    assert any(
        entry.get("adapter") == "adhesive_mix_cure_scope"
        for b in blocks_l
        for entry in (b.table_grid_json or {}).get("row_condition_contexts") or []
    )

    cl_a = _load_cached_content_list("araldite_2014_1")
    blocks_a = build_parsed_blocks("doc_a", "r1", cl_a, doc_type="TDS")
    real_ids = {b.block_id for b in blocks_a}
    kvs = extract_tds_plaintext_kv_tables(blocks_a, doc_id="doc_a", doc_type="TDS")
    assert kvs and all(r["value_block_id"] in real_ids for r in kvs[0]["rows"])


# ---------------------------------------------------------------------------
# 7. Toxic-review regression tests ([B1], [M1], [M2], [m2], [m4])
# ---------------------------------------------------------------------------


def test_b1_dual_state_split_never_overwrites_hallucinated_number() -> None:
    ctx, store = _grade_ctx(canonical="Zytel FR50", family="PA66")
    grid = {
        "has_valid_header": True,
        "header_row_count": 1,
        "num_rows": 2,
        "num_cols": 3,
        "footnote_map": {},
        "dual_state_slash_values": [
            {"row_idx": 1, "col_idx": 1, "raw": "10000/8000", "dry": "10000", "cond": "8000", "is_ocr_suspect": False},
        ],
        "cells": [
            [
                {"text": "Property", "row_headers": [], "col_headers": []},
                {"text": "Value (dry/cond.)", "row_headers": [], "col_headers": []},
                {"text": "Unit", "row_headers": [], "col_headers": []},
            ],
            [
                {"text": "Tensile modulus", "row_headers": ["Tensile modulus"], "col_headers": ["Property"]},
                {
                    "text": "10000/8000",
                    "row_headers": ["Tensile modulus"],
                    "col_headers": ["Value (dry/cond.)"],
                    "dual_state": {"raw": "10000/8000", "dry": "10000", "cond": "8000", "is_ocr_suspect": False},
                },
                {"text": "MPa", "row_headers": ["Tensile modulus"], "col_headers": ["Unit"]},
            ],
        ],
    }
    blk = ParsedBlockDraft(
        doc_id="d_fr50",
        block_id="b_halluc",
        parser_run_id="r1",
        page_no=1,
        reading_order_idx=0,
        block_type="table",
        content_text="Tensile modulus | 10000/8000 | MPa",
        content_hash="z" * 64,
        table_grid_json=grid,
    )
    hallucinated = ExtractedPropertyCandidate(
        property_name_std="tensile_modulus",
        raw_value_str="9999",
        raw_unit="MPa",
        condition_state="unspecified",
        source_row_idx=1,
        source_col_idx=1,
    )
    hallucinated_slash = ExtractedPropertyCandidate(
        property_name_std="tensile_modulus",
        raw_value_str="9999/8888",
        raw_unit="MPa",
        condition_state="unspecified",
        source_row_idx=1,
        source_col_idx=1,
    )
    out = _split_dual_state_candidates([hallucinated, hallucinated_slash], blk)
    assert [(c.raw_value_str, c.dual_state_split) for c in out] == [
        ("9999", None),
        ("9999/8888", None),
    ]
    d1 = verify_extracted_candidate(out[0], blk, ctx, store, doc_type="TDS")
    d2 = verify_extracted_candidate(out[1], blk, ctx, store, doc_type="TDS")
    assert "cell_value_mismatch" in d1.reason_codes
    assert d1.review_status == "pending_review"
    assert "cell_value_mismatch" in d2.reason_codes
    assert d2.review_status == "pending_review"


def test_m1_parse_candidates_strips_injected_server_provenance() -> None:
    injected = {
        "candidates": [
            {
                "property_name_std": "surface_resistivity",
                "raw_value_str": "1E12 Ohm",
                "raw_unit": "Ohm",
                "dual_state_split": "dry",
                "plaintext_kv_label_text": "Surface resistivity IEC 62631-3-2, Cure: 100 C",
                "plaintext_kv_label_block_id": "forged_blk",
                "condition_provenance_json": {"condition_temp_c": "cell"},
            }
        ]
    }
    parsed, err = _parse_candidates(injected, "")
    assert err is None
    assert len(parsed) == 1
    cand = parsed[0]
    assert cand.dual_state_split is None
    assert cand.plaintext_kv_label_text is None
    assert cand.plaintext_kv_label_block_id is None
    assert cand.condition_provenance_json == {}


def test_m2_and_m4_kv_cache_hash_isolated_cure_forwarded_and_error_recorded() -> None:
    shared_hash = "c" * 64
    blocks = [
        ParsedBlockDraft(
            doc_id="d_kv_iso",
            block_id="cure_1",
            parser_run_id="r1",
            page_no=1,
            reading_order_idx=0,
            block_type="text",
            content_text="Mechanical Cure: 4 h 80°C",
            content_hash="1" * 64,
        ),
        ParsedBlockDraft(
            doc_id="d_kv_iso",
            block_id="lbl_a",
            parser_run_id="r1",
            page_no=1,
            reading_order_idx=1,
            block_type="text",
            content_text="Flexural Strength",
            content_hash="2" * 64,
        ),
        ParsedBlockDraft(
            doc_id="d_kv_iso",
            block_id="val_a",
            parser_run_id="r1",
            page_no=1,
            reading_order_idx=2,
            block_type="text",
            content_text="61 MPa",
            content_hash=shared_hash,
        ),
        ParsedBlockDraft(
            doc_id="d_kv_iso",
            block_id="lbl_b",
            parser_run_id="r1",
            page_no=1,
            reading_order_idx=3,
            block_type="text",
            content_text="Tensile Strength",
            content_hash="3" * 64,
        ),
        ParsedBlockDraft(
            doc_id="d_kv_iso",
            block_id="val_b",
            parser_run_id="r1",
            page_no=1,
            reading_order_idx=4,
            block_type="text",
            content_text="61 MPa",
            content_hash=shared_hash,
        ),
    ]
    _, store = _grade_ctx(canonical="Araldite 2014/1", family="EPOXY")
    meta = DocumentMetadata(
        doc_id="d_kv_iso",
        doc_type="TDS",
        polymer_family="EPOXY",
        primary_canonical_grade="Araldite 2014/1",
    )
    seen_calls: list[dict[str, Any]] = []

    class _CapturingClient:
        def extract_structured(self, **kwargs: Any) -> Any:
            seen_calls.append(kwargs)
            user_payload = json.loads(kwargs["messages"][1]["content"])
            if "Tensile Strength" in str(user_payload.get("caption")):
                raise DashScopeError("simulated transient error")
            return SimpleNamespace(
                parsed_json={
                    "candidates": [
                        {
                            "property_name_std": "flexural_strength",
                            "raw_value_str": "61",
                            "raw_unit": "MPa",
                        }
                    ]
                },
                content="",
                from_cache=False,
                cache_key=kwargs["content_hash"],
                finish_reason="stop",
                usage={},
            )

    drafts, _, _, parse_failures = _extract_documents_blocks(
        blocks,
        store,
        meta,
        "grade-1",
        _CapturingClient(),  # type: ignore[arg-type]
        extract_text_blocks="none",
        model_id="qwen-plus",
        prompt_version="ext-v2",
        schema_version="mp-v2",
    )
    assert len(seen_calls) == 2
    # Derived hashes must differ across different labels AND differ from raw shared_hash!
    assert seen_calls[0]["content_hash"] != seen_calls[1]["content_hash"]
    assert seen_calls[0]["content_hash"] != shared_hash
    assert seen_calls[1]["content_hash"] != shared_hash
    # Original real blocks stay completely untouched.
    assert blocks[2].content_hash == shared_hash
    assert blocks[4].content_hash == shared_hash
    # Cure schedule forwarded in extraction payload caption.
    cap_a = json.loads(seen_calls[0]["messages"][1]["content"])["caption"]
    assert "4 h 80°C" in cap_a
    # Good block verified against real val_a.
    assert len(drafts) == 1 and drafts[0].block_id == "val_a"
    # [m4] DashScopeError recorded in parse_failures (never silently swallowed).
    assert any(
        f["block_id"] == "val_b" and f["reason_code"] == "extraction_failed_deferred"
        for f in parse_failures
    )


def test_m2_minor_chunk_block_remaps_row_condition_contexts() -> None:
    blk = ParsedBlockDraft(
        doc_id="d_chk",
        block_id="b_chk",
        parser_run_id="r1",
        page_no=1,
        reading_order_idx=0,
        block_type="table",
        content_text="t",
        content_hash="f" * 64,
        table_grid_json={
            "has_valid_header": True,
            "header_row_count": 1,
            "cells": [
                [{"text": "Property"}],
                [{"text": "R1"}],
                [{"text": "R2"}],
                [{"text": "R3"}],
            ],
            "row_condition_contexts": [
                {"row_idx": 1, "cure_schedule": "cure-1"},
                {"row_idx": 3, "cure_schedule": "cure-3"},
            ],
        },
    )
    chunked = _chunk_block(blk, order=[0, 2, 3], header_count=1)
    assert chunked.table_grid_json is not None
    assert chunked.table_grid_json["row_condition_contexts"] == [
        {"row_idx": 2, "cure_schedule": "cure-3"}
    ]
