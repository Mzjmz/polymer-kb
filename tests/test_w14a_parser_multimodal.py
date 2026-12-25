"""Wave 14-A Slice A2 unit tests: HTML <sup> scientific/unit fidelity, V2 header footnotes,
VLM figure chunk trust level, partial chunk failure safe_deferral, and optional extractor fields.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from polymer_kb.clients.dashscope import DashScopeError
from polymer_kb.domain.properties import normalize_property_value
from polymer_kb.ingestion.block_builder import ParsedBlockDraft
from polymer_kb.ingestion.extractor import (
    _CANDIDATE_FIELDS,
    _SYSTEM_PROMPT,
    ExtractedPropertyCandidate,
    extract_block_properties,
)
from polymer_kb.ingestion.grade_resolver import DocumentGradeContext
from polymer_kb.ingestion.pipeline import DocumentMetadata, _extract_documents_blocks
from polymer_kb.ingestion.table_grid import parse_table_html
from polymer_kb.sync.property_card import build_v2_parsed_chunks


def _cell(html: str, row: int = 0, col: int = 0) -> dict[str, Any]:
    grid = parse_table_html(html)
    return grid["cells"][row][col]


@pytest.mark.parametrize(
    ("cell_html", "expected_text"),
    [
        ("<table><tr><td>10<sup>15</sup> Ω·cm</td></tr></table>", "10^15 Ω·cm"),
        ("<table><tr><td>10<sup>16</sup></td></tr></table>", "10^16"),
        ("<table><tr><td>1.5×10<sup>-5</sup></td></tr></table>", "1.5×10^-5"),
        ("<table><tr><td>1.5×10<sup>−5</sup></td></tr></table>", "1.5×10^-5"),
        ("<table><tr><td>1.5*10<sup>–5</sup></td></tr></table>", "1.5*10^-5"),
        ("<table><tr><td>1.5·10<sup>+6</sup></td></tr></table>", "1.5·10^+6"),
        ("<table><tr><td>2.3e<sup>-4</sup></td></tr></table>", "2.3e^-4"),
        ("<table><tr><td>g/cm<sup>3</sup></td></tr></table>", "g/cm^3"),
        ("<table><tr><td>kJ/m<sup>2</sup></td></tr></table>", "kJ/m^2"),
        ("<table><tr><td>J/m<sup>2</sup></td></tr></table>", "J/m^2"),
        ("<table><tr><td>m<sup>2</sup></td></tr></table>", "m^2"),
        ("<table><tr><td>mm<sup>2</sup></td></tr></table>", "mm^2"),
        ("<table><tr><td>cm<sup>3</sup>/10min</td></tr></table>", "cm^3/10min"),
        ("<table><tr><td>s<sup>-1</sup></td></tr></table>", "s^-1"),
        ("<table><tr><td>K<sup>-1</sup></td></tr></table>", "K^-1"),
        ("<table><tr><td>(m·s)<sup>-1</sup></td></tr></table>", "(m·s)^-1"),
        ("<table><tr><td>(g/cm)<sup>3</sup></td></tr></table>", "(g/cm)^3"),
        ("<table><tr><td>(N·m)<sup>-1</sup></td></tr></table>", "(N·m)^-1"),
        ("<table><tr><td>10<sup>-5</sup></td></tr></table>", "10^-5"),
        ("<table><tr><td>10<sup>-1</sup></td></tr></table>", "10^-1"),
        ("<table><tr><td>10<sup>3</sup></td></tr></table>", "10^3"),
        ("<table><tr><td>10<sup>6</sup> Hz</td></tr></table>", "10^6 Hz"),
        ("<table><tr><td>10<sup>12</sup></td></tr></table>", "10^12"),
        ("<table><tr><td>2×10<sup>2</sup></td></tr></table>", "2×10^2"),
        ("<table><tr><td>lb/in<sup>2</sup></td></tr></table>", "lb/in^2"),
        ("<table><tr><td>ft·lb/in<sup>2</sup></td></tr></table>", "ft·lb/in^2"),
        ("<table><tr><td>1 in<sup>2</sup></td></tr></table>", "1 in^2"),
        ("<table><tr><td>23<sup>o</sup>C</td></tr></table>", "23°C"),
        ("<table><tr><td>23 <sup>o</sup>C</td></tr></table>", "23°C"),
        ("<table><tr><td>23<sup>°</sup>C</td></tr></table>", "23°C"),
        ("<table><tr><td>Ω·cm</td></tr></table>", "Ω·cm"),
        ("<table><tr><td>10 <sup>15</sup> Ω·cm</td></tr></table>", "10^15 Ω·cm"),
    ],
)
def test_sup_scientific_and_unit_exponents_preserved(cell_html: str, expected_text: str) -> None:
    cell = _cell(cell_html)
    assert cell["text"] == expected_text
    assert cell["footnote_markers"] == []


@pytest.mark.parametrize(
    ("cell_html", "expected_text", "expected_markers"),
    [
        ("<table><tr><td>Tensile Strength<sup>a</sup></td></tr></table>", "Tensile Strength", ["a"]),
        ("<table><tr><td>HDT<sup>1,2</sup></td></tr></table>", "HDT", ["1", "2"]),
        ("<table><tr><td>195 MPa<sup>*</sup></td></tr></table>", "195 MPa", ["*"]),
        ("<table><tr><td>195 MPa<sup>1</sup></td></tr></table>", "195 MPa", ["1"]),
        ("<table><tr><td>195<sup>1</sup></td></tr></table>", "195", ["1"]),
        ("<table><tr><td>110<sup>1</sup></td></tr></table>", "110", ["1"]),
        ("<table><tr><td>Method A<sup>†</sup></td></tr></table>", "Method A", ["†"]),
        ("<table><tr><td>Method A<sup>1</sup></td></tr></table>", "Method A", ["1"]),
        ("<table><tr><td>Method A<sup>2</sup></td></tr></table>", "Method A", ["2"]),
        ("<table><tr><td>Dry<sup>1</sup></td></tr></table>", "Dry", ["1"]),
        ("<table><tr><td>Min<sup>1</sup></td></tr></table>", "Min", ["1"]),
        ("<table><tr><td>Max<sup>2</sup></td></tr></table>", "Max", ["2"]),
        ("<table><tr><td>ASTM<sup>1</sup></td></tr></table>", "ASTM", ["1"]),
        ("<table><tr><td>ISO<sup>1</sup></td></tr></table>", "ISO", ["1"]),
        ("<table><tr><td>Note<sup>1</sup></td></tr></table>", "Note", ["1"]),
        ("<table><tr><td>Temp<sup>o</sup></td></tr></table>", "Temp", ["o"]),
        ("<table><tr><td>10<sup>15</sup> Ω·cm<sup>a</sup></td></tr></table>", "10^15 Ω·cm", ["a"]),
        ("<table><tr><td>kJ/m<sup>2</sup><sup>b</sup></td></tr></table>", "kJ/m^2", ["b"]),
        ("<table><tr><th>Thickness (mm)<sup>2</sup></th></tr></table>", "Thickness (mm)", ["2"]),
        ("<table><tr><th>Stress (MPa)<sup>2</sup></th></tr></table>", "Stress (MPa)", ["2"]),
        ("<table><tr><th>Time (s)<sup>2</sup></th></tr></table>", "Time (s)", ["2"]),
        ("<table><tr><th>Load (kg)<sup>3</sup></th></tr></table>", "Load (kg)", ["3"]),
        ("<table><tr><td>Method 10<sup>1</sup></td></tr></table>", "Method 10", ["1"]),
        ("<table><tr><td>ISO 10<sup>2</sup></td></tr></table>", "ISO 10", ["2"]),
        ("<table><tr><td>Table 10<sup>1</sup></td></tr></table>", "Table 10", ["1"]),
        ("<table><tr><td>Fig. 10<sup>2</sup></td></tr></table>", "Fig. 10", ["2"]),
        ("<table><tr><td>Test 10<sup>1</sup></td></tr></table>", "Test 10", ["1"]),
        ("<table><tr><td>Sample 10<sup>1</sup></td></tr></table>", "Sample 10", ["1"]),
        ("<table><tr><td>Run 10<sup>1</sup></td></tr></table>", "Run 10", ["1"]),
        ("<table><tr><td>Grade 10<sup>1</sup></td></tr></table>", "Grade 10", ["1"]),
        ("<table><tr><td>measured in<sup>2</sup></td></tr></table>", "measured in", ["2"]),
        ("<table><tr><td>23 <sup>o</sup>Condition</td></tr></table>", "23 Condition", ["o"]),
    ],
)
def test_sup_footnote_markers_still_extracted(
    cell_html: str, expected_text: str, expected_markers: list[str]
) -> None:
    cell = _cell(cell_html)
    assert cell["text"] == expected_text
    assert cell["footnote_markers"] == expected_markers


def test_sup_unit_outputs_compatible_with_domain_normalizer() -> None:
    density_unit = _cell("<table><tr><td>g/cm<sup>3</sup></td></tr></table>")["text"]
    impact_unit = _cell("<table><tr><td>kJ/m<sup>2</sup></td></tr></table>")["text"]
    d_res = normalize_property_value("density", "1.42", density_unit)
    i_res = normalize_property_value("notched_impact_kj_m2", "12.5", impact_unit)
    assert d_res.ok and d_res.si_lower == pytest.approx(1.42)
    assert i_res.ok and i_res.si_lower == pytest.approx(12.5)


def test_v2_big_table_slices_preserve_header_and_caption_footnotes() -> None:
    header = [
        {"text": "Grade", "footnote_markers": []},
        {"text": "Tensile Strength", "footnote_markers": ["a"]},
        {"text": "HDT", "footnote_markers": ["b"]},
    ]
    data_rows = []
    for i in range(15):
        row_markers = ["c"] if i == 12 else []
        data_rows.append(
            [
                {"text": f"PA66-G{i}", "footnote_markers": []},
                {"text": f"{150 + i} MPa", "footnote_markers": []},
                {"text": f"{220 + i} °C", "footnote_markers": row_markers},
            ]
        )
    block_row = {
        "block_id": "blk_big_tbl_fn",
        "doc_id": "doc_fn",
        "block_type": "table",
        "page_no": 2,
        "bbox": [{"page": 2, "coords": [0, 0, 100, 100]}],
        "caption": "Table 1 Mechanical Properties<sup>d</sup>",
        "content_text": "table",
        "linked_footnote_text": (
            "a: Dry as molded\n"
            "b: Tested at 1.8 MPa\n"
            "c: Measured on annealed bar\n"
            "d: Typical datasheet values"
        ),
        "table_grid_json": {
            "has_valid_header": True,
            "header_row_count": 1,
            "num_rows": 1 + len(data_rows),
            "num_cols": 3,
            "cells": [header, *data_rows],
            "footnote_map": {},
        },
    }
    doc_row = {
        "doc_id": "doc_fn",
        "doc_type": "TDS",
        "polymer_family": "PA66",
        "scope_tag": "public",
        "title": "PA66 Datasheet.pdf",
    }
    chunks = build_v2_parsed_chunks(block_row, doc_row, max_table_rows=6)
    assert len(chunks) >= 3
    for chunk in chunks:
        assert "a: Dry as molded" in chunk.footnote_text
        assert "b: Tested at 1.8 MPa" in chunk.footnote_text
        assert "d: Typical datasheet values" in chunk.footnote_text
        assert chunk.trust_level == "raw_fact"
    # Row-specific footnote c appears only in the slice containing row 12.
    assert "c: Measured on annealed bar" not in chunks[0].footnote_text
    assert "c: Measured on annealed bar" in chunks[-1].footnote_text


def test_v2_caption_scientific_and_unit_sup_do_not_pollute_footnotes() -> None:
    header = [
        {"text": "Grade", "footnote_markers": []},
        {"text": "Resistivity", "footnote_markers": []},
    ]
    data_rows = [
        [{"text": f"G{i}", "footnote_markers": []}, {"text": f"{i}e15", "footnote_markers": []}]
        for i in range(12)
    ]
    block_row = {
        "block_id": "blk_cap_sci_fn",
        "doc_id": "doc_fn2",
        "block_type": "table",
        "page_no": 3,
        "bbox": [{"page": 3, "coords": [0, 0, 100, 100]}],
        "caption": "Table 2 Volume Resistivity (10<sup>15</sup> Ω·cm) & Density (g/cm<sup>3</sup>) at 23<sup>o</sup>C<sup>a</sup>",
        "content_text": "table",
        "linked_footnote_text": (
            "a: Dry as molded\n"
            "3: UNRELATED footnote 3 from unit exponent\n"
            "15: UNRELATED footnote 15 from sci exponent\n"
            "o: UNRELATED footnote o from degree symbol"
        ),
        "table_grid_json": {
            "has_valid_header": True,
            "header_row_count": 1,
            "num_rows": 1 + len(data_rows),
            "num_cols": 2,
            "cells": [header, *data_rows],
            "footnote_map": {},
        },
    }
    doc_row = {
        "doc_id": "doc_fn2",
        "doc_type": "TDS",
        "polymer_family": "PA66",
        "scope_tag": "public",
        "title": "PA66 Electrical.pdf",
    }
    chunks = build_v2_parsed_chunks(block_row, doc_row, max_table_rows=5)
    assert len(chunks) >= 2
    for chunk in chunks:
        assert "a: Dry as molded" in chunk.footnote_text
        assert "UNRELATED footnote 3" not in chunk.footnote_text
        assert "UNRELATED footnote 15" not in chunk.footnote_text
        assert "UNRELATED footnote o" not in chunk.footnote_text


def test_vlm_figure_chunk_trust_level_model_extracted_vs_raw_fact() -> None:
    doc_row = {
        "doc_id": "doc_vlm",
        "doc_type": "PAPER",
        "polymer_family": "PVDF",
        "scope_tag": "public",
        "title": "PVDF Study.pdf",
    }
    fig_block = {
        "block_id": "blk_fig_1",
        "doc_id": "doc_vlm",
        "block_type": "text",
        "page_no": 4,
        "bbox": [{"page": 4, "coords": [10, 20, 200, 180]}],
        "caption": "Fig. 2 FTIR spectra of PVDF films.",
        "content_text": "[Figure Summary] Figure Type: FTIR spectrum. Peak at 840 cm-1.",
        "merge_audit_json": {"kind": "figure_summary", "vlm_enriched": True},
    }
    text_block = {
        "block_id": "blk_txt_1",
        "doc_id": "doc_vlm",
        "block_type": "text",
        "page_no": 4,
        "bbox": [{"page": 4, "coords": [10, 200, 200, 260]}],
        "content_text": "Native PDF paragraph extracted from MinerU.",
    }
    table_block = {
        "block_id": "blk_tbl_1",
        "doc_id": "doc_vlm",
        "block_type": "table",
        "page_no": 5,
        "bbox": [{"page": 5, "coords": [10, 10, 200, 100]}],
        "content_text": "Property | Value\nDensity | 1.78 g/cm^3",
    }
    fig_chunks = build_v2_parsed_chunks(fig_block, doc_row)
    text_chunks = build_v2_parsed_chunks(text_block, doc_row)
    table_chunks = build_v2_parsed_chunks(table_block, doc_row)

    assert fig_chunks[0].trust_level == "model_extracted"
    assert text_chunks[0].trust_level == "raw_fact"
    assert table_chunks[0].trust_level == "raw_fact"


def test_partial_table_chunk_failure_sets_safe_deferral_and_pipeline_review_alert() -> None:
    header = [{"text": f"Col{i}"} for i in range(5)]
    cells = [header] + [
        [{"text": "PA66-G1"} if c == 0 else {"text": "85"} for c in range(5)]
        for _ in range(12)
    ]
    block = ParsedBlockDraft(
        doc_id="doc-partial",
        parser_run_id="run-1",
        block_type="table",
        page_no=1,
        block_id="blk-partial",
        content_hash="9" * 64,
        content_text="wide table",
        table_grid_json={
            "has_valid_header": True,
            "header_row_count": 1,
            "header_row_indices": [0],
            "num_rows": len(cells),
            "num_cols": 5,
            "cells": cells,
            "footnote_map": {},
        },
    )
    ctx = DocumentGradeContext(
        primary_grade_id="grade_pa66",
        primary_canonical_grade="PA66-G1",
        is_single_grade_table=True,
        polymer_family="PA66",
        manufacturer=None,
        doc_id="doc-partial",
    )
    call_idx = 0

    class _PartialFailClient:
        def extract_structured(self, **_kwargs: Any) -> SimpleNamespace:
            nonlocal call_idx
            idx = call_idx
            call_idx += 1
            if idx == 1:
                raise DashScopeError("transient chunk error")
            return SimpleNamespace(
                parsed_json={
                    "candidates": [
                        {
                            "property_name_std": "tensile_strength",
                            "raw_value_str": "85",
                            "raw_unit": "MPa",
                            "source_row_idx": 1,
                            "source_col_idx": 1,
                        }
                    ]
                },
                content="{}",
                from_cache=False,
                cache_key="a" * 64,
            )

    res = extract_block_properties(block, ctx, _PartialFailClient())  # type: ignore[arg-type]
    assert res.parse_failed is True
    assert res.error_reason == "partial_chunk_failure"
    assert res.safe_deferral is True
    assert res.deferral_reason == "partial_table_chunk_failed"
    assert len(res.candidates) >= 1
    assert res.extraction_meta_json["failed_chunks"]

    # Pipeline records partial_table_chunk_failed with is_safe_deferral=True while keeping drafts.
    call_idx = 0

    class _FakeGradeStore:
        def register_grade(self, **_kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(grade_id="grade_pa66")

        def resolve(self, *_args: Any, **_kwargs: Any) -> Any:
            return SimpleNamespace(
                grade_id="grade_pa66",
                canonical_grade="PA66-G1",
                status="resolved",
                match_method="primary",
                is_safe_deferral=False,
                reason_code=None,
            )

        def lookup(self, *_args: Any, **_kwargs: Any) -> Any:
            return SimpleNamespace(grade_id="grade_pa66", canonical_grade="PA66-G1")

    meta = DocumentMetadata(
        doc_type="TDS",
        polymer_family="PA66",
        primary_canonical_grade="PA66-G1",
    )
    drafts, extracted, candidates, parse_failures = _extract_documents_blocks(
        [block],
        _FakeGradeStore(),  # type: ignore[arg-type]
        meta,
        "grade_pa66",
        _PartialFailClient(),  # type: ignore[arg-type]
        extract_text_blocks="none",
        model_id="qwen-plus",
        prompt_version="ext-v1",
        schema_version="mp-v1",
        allow_paper_plus_minus=False,
    )
    assert extracted == 1
    assert candidates >= 1
    assert len(drafts) >= 1
    assert len(parse_failures) == 1
    assert parse_failures[0]["reason_code"] == "partial_table_chunk_failed"
    assert parse_failures[0]["is_safe_deferral"] is True


def test_candidate_optional_load_kg_and_direction_compat() -> None:
    # Legacy constructor without new optional fields still works.
    legacy = ExtractedPropertyCandidate(property_name_std="tensile_strength", raw_value_str="85")
    assert legacy.condition_load_kg is None
    assert legacy.condition_direction is None

    # New optional fields parse and normalize cleanly.
    mfr = ExtractedPropertyCandidate.model_validate(
        {
            "property_name_std": "melt_flow_rate",
            "raw_value_str": "12.5",
            "raw_unit": "g/10min",
            "condition_load_kg": "2.16 kg",
        }
    )
    assert mfr.condition_load_kg == pytest.approx(2.16)

    for raw_dir, expected in [
        ("md", "MD"),
        ("Machine Direction", "MD"),
        ("parallel", "MD"),
        ("td", "TD"),
        ("transverse", "TD"),
        ("cross-flow", "TD"),
        ("iso", "ISO"),
        ("Isotropic", "ISO"),
        ("unknown_xyz", None),
        ("", None),
    ]:
        cand = ExtractedPropertyCandidate.model_validate(
            {
                "property_name_std": "mold_shrinkage",
                "raw_value_str": "0.5",
                "raw_unit": "%",
                "condition_direction": raw_dir,
            }
        )
        assert cand.condition_direction == expected

    # Prompt includes the new optional condition keys (21 total fields with condition_load_kg & condition_direction).
    assert len(_CANDIDATE_FIELDS) == 21
    assert "condition_load_kg" in _SYSTEM_PROMPT
    assert "condition_direction" in _SYSTEM_PROMPT
