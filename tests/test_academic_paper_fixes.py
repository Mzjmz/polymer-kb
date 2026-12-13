"""Academic-paper fixes found on live MinerU v4 tables.

The HTML snippets are copied from cached papers. Nothing here calls MinerU
or DashScope.
"""

from __future__ import annotations

import inspect

import pytest

from polymer_kb.clients.mineru import MinerUClient
from polymer_kb.domain.intervals import InvalidIntervalError, parse_value_expression
from polymer_kb.domain.properties import UnsupportedUnitError, normalize_property_value
from polymer_kb.ingestion import (
    DocumentGradeContext,
    ExtractedPropertyCandidate,
    GradeStore,
    make_grade_id,
    resolve_or_create_grade_id,
    verify_extracted_candidate,
)
from polymer_kb.ingestion.block_builder import ParsedBlockDraft
from polymer_kb.ingestion.extractor import _SYSTEM_PROMPT
from polymer_kb.ingestion.pipeline import DocumentMetadata, _grade_context
from polymer_kb.ingestion.table_grid import _is_pure_data_row, parse_table_html

_ZH_MECH = (
    r"<table><tr><td>样品</td>"
    r"<td>缺口冲击强度/ $\text{kJ} \cdot \text{m}^{-2}$ </td>"
    r"<td>拉伸强度/MPa</td><td>断裂伸长率/%</td></tr>"
    r"<tr><td>EP</td><td> $13.7 \pm 0.5$ </td>"
    r"<td> $35.1 \pm 1.4$ </td><td> $3.25 \pm 0.4$ </td></tr>"
    r"<tr><td>ADP-NRs/EP</td><td> $18.8 \pm 0.7$ </td>"
    r"<td> $42.3 \pm 1.6$ </td><td> $4.54 \pm 0.8$ </td></tr></table>"
)
_ZH_UL = (
    '<table><tr><td rowspan="2">样品</td><td colspan="3">UL.94</td>'
    '<td rowspan="2">等级</td><td rowspan="2">LOI/%</td></tr>'
    r"<tr><td> $t_1/s$ </td><td> $t_2/s$ </td><td> $t_1+t_2/s$ </td></tr>"
    "<tr><td>EP</td><td>&gt;60</td><td>&gt;60</td><td>Failing</td>"
    "<td>NR</td><td>19.2</td></tr>"
    "<tr><td>ADP-NRs/EP</td><td>1</td><td>1</td><td>2</td>"
    "<td>V-0</td><td>30.7</td></tr></table>"
)
_EN_TENSILE = (
    r"<table><tr><td>Material</td><td>Tensile Strength (MPa)</td>"
    r"<td>Elastic Modulus (MPa)</td><td>Elongation at Break (%)</td></tr>"
    r"<tr><td>PA6</td><td> $65.0 \pm 2.5$ </td><td> $2400 \pm 120$ </td>"
    r"<td> $55 \pm 6$ </td></tr>"
    r"<tr><td>PA6 + rAF 15 wt.%</td><td> $72.0 \pm 2.8$ </td>"
    r"<td> $3100 \pm 150$ </td><td> $18 \pm 3$ </td></tr>"
    r"<tr><td>PA6 + rAF 30 wt.%</td><td> $78.0 \pm 3.0$ </td>"
    r"<td> $3800 \pm 180$ </td><td> $8.0 \pm 1.5$ </td></tr></table>"
)
_EN_UL = (
    r"<table><tr><td>Material</td><td>UL-94 Rating</td><td> $t_1$ (s)</td>"
    r"<td>Dripping</td></tr>"
    r"<tr><td>PA6</td><td>V-2</td><td>6.8</td><td>Yes</td></tr>"
    r"<tr><td>PA6 + rAF 30 wt.%</td><td>V-0</td><td>2.3</td><td>No</td></tr>"
    r"</table>"
)
_EN_HDT = (
    r"<table><tr><td>Material</td><td>HDT (°C)</td></tr>"
    r"<tr><td>PA6</td><td>55</td></tr></table>"
)
_TENSILE_DATA = (
    "<table><tr><td>Tensile Strength</td><td>ISO 527</td>"
    "<td>185</td><td>MPa</td></tr></table>"
)
_PRIMARY = "Zytel 70G33L"
_PRIMARY_ID = "grade_primary"


def _cell(grid: dict, text: str) -> tuple[int, int, dict]:
    seen: list[str] = []
    for row_index, row in enumerate(grid["cells"]):
        for col_index, cell in enumerate(row):
            seen.append(cell["text"])
            if cell["text"] == text:
                return row_index, col_index, cell
    raise AssertionError(f"{text!r} not in {seen!r}")


def _paper_context(*, family: str = "EPOXY") -> DocumentGradeContext:
    return DocumentGradeContext(
        polymer_family=family,
        is_single_grade_table=False,
        allow_sample_codes=True,
        doc_id="paper-1",
    )


def _block(grid: dict) -> ParsedBlockDraft:
    return ParsedBlockDraft(
        doc_id="paper-1",
        parser_run_id="run-1",
        block_type="table",
        page_no=1,
        block_id="block-paper",
        content_hash="hash-paper",
        table_grid_json=grid,
    )


def _candidate(**overrides: object) -> ExtractedPropertyCandidate:
    payload: dict[str, object] = {
        "property_name_std": "notched_impact_kj_m2",
        "property_name_raw": "缺口冲击强度",
        "raw_value_str": r"$13.7 \pm 0.5$",
        "raw_unit": "kJ·m⁻²",
        "grade_raw": "EP",
        "source_row_idx": 1,
        "source_col_idx": 1,
        "evidence_page": 1,
    }
    payload.update(overrides)
    return ExtractedPropertyCandidate.model_validate(payload)


def test_real_academic_tables_keep_a_sample_stub_and_a_valid_header() -> None:
    mechanical = parse_table_html(_ZH_MECH)
    assert mechanical["has_valid_header"] is True
    assert mechanical["header_row_count"] == 1
    _row, _col, impact = _cell(mechanical, r"$13.7 \pm 0.5$")
    assert impact["row_headers"] == ["EP"]
    assert "样品" not in impact["row_headers"]
    assert any("缺口冲击强度" in header for header in impact["col_headers"])
    _row, _col, rods = _cell(mechanical, "ADP-NRs/EP")
    assert rods["row_headers"] == []

    flame = parse_table_html(_ZH_UL)
    assert flame["has_valid_header"] is True
    assert flame["header_row_count"] == 2
    _row, _col, burn = _cell(flame, ">60")
    assert burn["row_headers"] == ["EP"]
    assert burn["col_headers"][0] == "UL.94"
    assert r"$t_1/s$" in burn["col_headers"]
    _row, _col, loi = _cell(flame, "30.7")
    assert loi["row_headers"] == ["ADP-NRs/EP"]
    assert "样品" not in loi["row_headers"]
    assert "LOI/%" in loi["col_headers"]

    tensile = parse_table_html(_EN_TENSILE)
    assert tensile["has_valid_header"] is True
    assert tensile["header_row_count"] == 1
    _row, _col, neat = _cell(tensile, r"$65.0 \pm 2.5$")
    assert neat["row_headers"] == ["PA6"]
    assert "Tensile Strength (MPa)" in neat["col_headers"]
    _row, _col, filled = _cell(tensile, r"$78.0 \pm 3.0$")
    assert filled["row_headers"] == ["PA6 + rAF 30 wt.%"]

    rating = parse_table_html(_EN_UL)
    assert rating["has_valid_header"] is True
    _row, _col, v0 = _cell(rating, "V-0")
    assert v0["row_headers"] == ["PA6 + rAF 30 wt.%"]
    assert "UL-94 Rating" in v0["col_headers"]

    hdt = parse_table_html(_EN_HDT)
    assert hdt["has_valid_header"] is True
    _row, _col, heat = _cell(hdt, "55")
    assert heat["row_headers"] == ["PA6"]
    assert heat["col_headers"] == ["HDT (°C)"]

    bare = parse_table_html(_TENSILE_DATA)
    assert bare["has_valid_header"] is False
    assert bare["header_row_count"] == 0
    assert _is_pure_data_row(["Tensile Strength", "ISO 527", "185", "MPa"]) is True


def test_latex_plus_minus_matches_the_cell_and_stays_pending() -> None:
    for raw in (r"$13.7 \pm 0.5$", r"13.7 \pm 0.5", "13.7 ± 0.5"):
        parsed = parse_value_expression(raw)
        assert parsed.value_relation == "plus_minus_unsupported"
        assert parsed.raw_lower is None and parsed.raw_upper is None

    grid = parse_table_html(_ZH_MECH)
    row_index, col_index, _cell_info = _cell(grid, r"$13.7 \pm 0.5$")
    block = _block(grid)
    for raw in (r"$13.7 \pm 0.5$", "13.7 ± 0.5"):
        draft = verify_extracted_candidate(
            _candidate(raw_value_str=raw, source_row_idx=row_index, source_col_idx=col_index),
            block,
            _paper_context(),
            GradeStore(),
        )
        assert "cell_value_mismatch" not in draft.reason_codes
        assert draft.reason_codes == ["plus_minus_unsupported"]
        assert draft.value_relation == "plus_minus_unsupported"
        assert draft.review_status == "pending_review"
        assert draft.si_lower is None and draft.si_upper is None
        assert draft.canonical_grade == "EP"
        assert draft.grade_id == make_grade_id("EP")

    mismatch = verify_extracted_candidate(
        _candidate(raw_value_str="13.7", source_row_idx=row_index, source_col_idx=col_index),
        block,
        _paper_context(),
        GradeStore(),
    )
    assert "cell_value_mismatch" in mismatch.reason_codes

    english = parse_table_html(_EN_TENSILE)
    en_row, en_col, _en_cell = _cell(english, r"$65.0 \pm 2.5$")
    matched = verify_extracted_candidate(
        _candidate(
            property_name_std="tensile_strength",
            property_name_raw="Tensile Strength",
            raw_value_str="65.0 ± 2.5",
            raw_unit="MPa",
            grade_raw="PA6",
            source_row_idx=en_row,
            source_col_idx=en_col,
        ),
        _block(english),
        _paper_context(family="PA66"),
        GradeStore(),
    )
    assert "cell_value_mismatch" not in matched.reason_codes
    assert matched.reason_codes == ["plus_minus_unsupported"]
    assert matched.canonical_grade == "PA6"
    assert matched.review_status == "pending_review"

    with pytest.raises(InvalidIntervalError, match="reversed range"):
        parse_value_expression("200-100")


@pytest.mark.parametrize(
    "unit",
    ["kJ·m⁻²", "kJ·m^-2", "kJ·m-2", "kJ*m^-2"],
)
def test_impact_area_units_with_middle_dot_or_caret_are_identity(unit: str) -> None:
    result = normalize_property_value("notched_impact_kj_m2", "10", unit)
    assert result.ok is True
    assert result.si_lower == pytest.approx(10)
    assert result.si_upper == pytest.approx(10)


def test_impact_linear_units_and_uninverted_area_stay_rejected() -> None:
    for unit in ("J/m", "ft·lb/in", "kJ·m²"):
        with pytest.raises(UnsupportedUnitError):
            normalize_property_value("notched_impact_kj_m2", "10", unit)


def test_paper_sample_codes_stay_distinct_and_tds_rules_stay_put() -> None:
    labels = [
        "EP",
        "ADP-NRs/EP",
        "PA6",
        "PA6 + rAF 15 wt.%",
        "PA6 + rAF 30 wt.%",
    ]
    paper = GradeStore()
    resolved = {
        label: resolve_or_create_grade_id(label, _paper_context(family="PA66"), paper)
        for label in labels
    }
    assert all(item.resolved and item.match_kind == "independent_grade" for item in resolved.values())
    assert {item.canonical_grade for item in resolved.values()} == set(labels)
    assert len({item.grade_id for item in resolved.values()}) == len(labels)
    assert resolved["PA6 + rAF 15 wt.%"].canonical_grade != "PA6"
    assert resolved["PA6 + rAF 15 wt.%"].canonical_grade != "PA6 15"
    assert resolved["EP"].grade_id == make_grade_id("EP")
    neat = resolve_or_create_grade_id("Neat EP", _paper_context(), GradeStore())
    assert neat.resolved is True
    assert neat.canonical_grade == "Neat EP"
    assert neat.match_kind == "independent_grade"
    polyamide = resolve_or_create_grade_id("PA", _paper_context(family="PA66"), GradeStore())
    assert polyamide.canonical_grade == "PA"
    assert polyamide.grade_id != resolved["PA6"].grade_id

    for header in (
        "Material",
        "Tensile Strength (MPa)",
        "LOI/%",
        "UL-94 Rating",
        "Dripping",
        "MPA",
        "样品",
        "等级",
        r"缺口冲击强度/ $\text{kJ} \cdot \text{m}^{-2}$",
    ):
        blocked = resolve_or_create_grade_id(header, _paper_context(), GradeStore())
        assert blocked.resolved is False
        assert blocked.failure_reason == "missing_grade_identifier"

    commercial = _commercial_context(allow_sample_codes=False)
    flagged = _commercial_context(allow_sample_codes=True)
    for context in (commercial, flagged):
        completed = resolve_or_create_grade_id("70G33L", context, _primary_store())
        assert completed.match_kind == "trademark_completion"
        assert completed.canonical_grade == _PRIMARY
        assert completed.grade_id == _PRIMARY_ID
        typical = resolve_or_create_grade_id("Typical", context, _primary_store())
        assert typical.match_kind == "generic_column"
        assert typical.grade_id == _PRIMARY_ID

    tds = DocumentGradeContext(
        polymer_family="PA66",
        is_single_grade_table=False,
        allow_sample_codes=False,
    )
    store = GradeStore()
    for label in ("EP", "PA", "ADP/EP", "ADP-NRs/EP"):
        missing = resolve_or_create_grade_id(label, tds, store)
        assert missing.resolved is False
        assert missing.failure_reason == "missing_grade_identifier"
    plain = resolve_or_create_grade_id("PA6", tds, store)
    assert plain.resolved is True
    assert plain.canonical_grade == "PA6"
    low = resolve_or_create_grade_id("PA6 + rAF 15 wt.%", tds, store)
    high = resolve_or_create_grade_id("PA6 + rAF 30 wt.%", tds, store)
    assert low.canonical_grade == "+ rAF wt.% PA6 15"
    assert high.canonical_grade == "+ rAF wt.% PA6 30"
    assert low.base_grade_code == "PA6 15"
    assert high.base_grade_code == "PA6 30"
    assert low.grade_id != high.grade_id
    assert low.canonical_grade != "PA6 + rAF 15 wt.%"
    assert low.canonical_grade != "PA6"


def test_paper_documents_opt_into_sample_codes_and_mineru_waits_longer() -> None:
    block = ParsedBlockDraft(
        doc_id="doc-paper",
        parser_run_id="run-1",
        block_type="text",
        page_no=1,
    )
    paper = _grade_context(
        block,
        DocumentMetadata(doc_id="doc-paper", doc_type="PAPER", polymer_family="EPOXY"),
        None,
    )
    tds = _grade_context(
        block,
        DocumentMetadata(doc_id="doc-tds", doc_type="TDS", polymer_family="PA66"),
        None,
    )
    assert paper.allow_sample_codes is True
    assert tds.allow_sample_codes is False
    assert DocumentGradeContext().allow_sample_codes is False

    signature = inspect.signature(MinerUClient.__init__)
    assert signature.parameters["timeout"].default == 120.0
    assert signature.parameters["max_polls"].default == 90
    assert signature.parameters["poll_interval_s"].default == 3.0

    assert "sample-per-row academic tables" in _SYSTEM_PROMPT
    assert "sample name in grade_raw" in _SYSTEM_PROMPT
    assert "column-header unit in raw_unit" in _SYSTEM_PROMPT
    assert "Copy raw_value_str verbatim from the cell." in _SYSTEM_PROMPT


def _commercial_context(*, allow_sample_codes: bool) -> DocumentGradeContext:
    return DocumentGradeContext(
        primary_grade_id=_PRIMARY_ID,
        primary_canonical_grade=_PRIMARY,
        is_single_grade_table=True,
        polymer_family="PA66",
        manufacturer="DuPont",
        allow_sample_codes=allow_sample_codes,
    )


def _primary_store() -> GradeStore:
    store = GradeStore()
    store.register_grade(
        grade_id=_PRIMARY_ID,
        canonical_grade=_PRIMARY,
        polymer_family="PA66",
        manufacturer="DuPont",
        base_grade_code="70G33L",
    )
    return store
