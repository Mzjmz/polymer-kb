"""Wave 7B Track 2 unit tests: academic headers, footnote linking, and non-grade filtering."""

from __future__ import annotations

from typing import Any

import pytest

from polymer_kb.ingestion import (
    DocumentGradeContext,
    GradeStore,
    build_parsed_blocks,
    parse_table_html,
    resolve_or_create_grade_id,
)
from polymer_kb.ingestion.table_grid import (
    _EN_HEADERS,
    _ZH_HEADERS,
    _looks_like_unit_segment,
)

DOC = "doc-wave7b"
RUN = "run-wave7b"
PAGE = [600, 800]


def _blocks(payload: list[dict[str, Any]]) -> list[Any]:
    return build_parsed_blocks(DOC, RUN, payload)


def _tables(blocks: list[Any]) -> list[Any]:
    return [block for block in blocks if block.block_type == "table"]


def _table(
    html: str,
    *,
    y0: float = 80,
    y1: float = 220,
    footnotes: list[str] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "type": "table",
        "page_idx": 0,
        "bbox": [40, y0, 560, y1],
        "page_size": PAGE,
        "table_body": html,
    }
    if footnotes is not None:
        item["table_footnote"] = footnotes
    return item


def test_academic_polymer_row0_headers_are_valid_and_data_rows_stay_invalid() -> None:
    zh_table = parse_table_html(
        "<table>"
        "<tr><td>样品编号</td><td>拉伸强度 (MPa)</td><td>断裂伸长率 (%)</td></tr>"
        "<tr><td>S1</td><td>65.2</td><td>12.4</td></tr>"
        "</table>"
    )
    assert zh_table["has_valid_header"] is True
    assert zh_table["header_row_count"] == 1
    assert zh_table["cells"][1][1]["col_headers"] == ["拉伸强度 (MPa)"]

    en_table = parse_table_html(
        "<table>"
        "<tr><td>Sample</td><td>Td5% (°C)</td><td>Char700 (%)</td>"
        "<td>LOI (%)</td><td>UL-94</td></tr>"
        "<tr><td>EP</td><td>345</td><td>12.5</td><td>20.1</td><td>NR</td></tr>"
        "</table>"
    )
    assert en_table["has_valid_header"] is True
    assert en_table["header_row_count"] == 1

    bare_property_headers = parse_table_html(
        "<table>"
        "<tr><td>拉伸强度</td><td>弯曲模量</td><td>残炭率</td><td>密度</td></tr>"
        "<tr><td>68.5</td><td>2400</td><td>18.2</td><td>1.18</td></tr>"
        "</table>"
    )
    assert bare_property_headers["has_valid_header"] is True
    assert bare_property_headers["header_row_count"] == 1

    # Pure-data Row 0 with standard MUST remain invalid.
    pure_data = parse_table_html(
        "<table><tr><td>Tensile Strength</td><td>ISO 527</td>"
        "<td>185</td><td>MPa</td></tr></table>"
    )
    assert pure_data["has_valid_header"] is False
    assert pure_data["header_row_count"] == 0

    # Pure-data Row 0 WITHOUT standard MUST also remain invalid.
    pure_data_no_std = parse_table_html(
        "<table><tr><td>Tensile Strength</td><td>185</td><td>MPa</td></tr></table>"
    )
    assert pure_data_no_std["has_valid_header"] is False
    assert pure_data_no_std["header_row_count"] == 0

    pure_data_zh = parse_table_html(
        "<table><tr><td>拉伸强度</td><td>185</td><td>MPa</td></tr></table>"
    )
    assert pure_data_zh["has_valid_header"] is False
    assert pure_data_zh["header_row_count"] == 0

    # Header followed by property-name data rows MUST NOT promote data rows.
    vertical_table = parse_table_html(
        "<table>"
        "<tr><td>性能</td><td>数值</td><td>单位</td></tr>"
        "<tr><td>拉伸强度</td><td>185</td><td>MPa</td></tr>"
        "<tr><td>弯曲强度</td><td>240</td><td>MPa</td></tr>"
        "</table>"
    )
    assert vertical_table["has_valid_header"] is True
    assert vertical_table["header_row_count"] == 1

    # Ensure expanded academic headers are present in exported sets.
    assert {"样品编号", "质量分数", "工艺参数", "力学性能", "拉伸强度", "残炭率"} <= _ZH_HEADERS
    assert {"sample code", "wt%", "phr", "td5%", "char yield", "phrr", "mfr"} <= _EN_HEADERS


@pytest.mark.parametrize(
    "unit",
    [
        "°C",
        "℃",
        "kJ/m²",
        "kJ/m2",
        "J/m",
        "wt%",
        "wt.%",
        "g/cm³",
        "g/cm3",
        "g/10 min",
        "rpm",
        "mm",
        "μm",
        "Hz",
        "MHz",
        "S/m",
        "S/cm",
        "Ω·cm",
        "kW/m²",
        "kW/m2",
        "MJ/m²",
        "MJ/m2",
        "Pa·s",
        "mPa·s",
        "min",
        "h",
        "s",
        "K",
    ],
)
def test_looks_like_unit_segment_accepts_polymer_units(unit: str) -> None:
    assert _looks_like_unit_segment(unit) is True


@pytest.mark.parametrize("token", ["EP", "PA66", "ADP", "PLA", "PP", "GF"])
def test_looks_like_unit_segment_rejects_non_units(token: str) -> None:
    assert _looks_like_unit_segment(token) is False


def test_label_unit_headers_with_symbols_and_slashes() -> None:
    grid = parse_table_html(
        "<table>"
        "<tr><td>Sample</td><td>T5% (°C)</td><td>Td5% / °C</td>"
        "<td>σ (MPa)</td><td>εb (%)</td><td>E (GPa)</td></tr>"
        "<tr><td>S1</td><td>310</td><td>312</td><td>65</td><td>14</td><td>2.4</td></tr>"
        "</table>"
    )
    assert grid["has_valid_header"] is True
    assert grid["header_row_count"] == 1


def test_multi_marker_and_prefixed_footnotes_link_all_matching_markers() -> None:
    # 1. Prefixed English multi-marker block with bare a / b after "Note:"
    t1 = _table(
        "<table><thead><tr><th>Sample</th><th>Value</th></tr></thead>"
        "<tbody><tr><td>S1</td><td>65<sup>a</sup></td></tr>"
        "<tr><td>S2</td><td>72<sup>b</sup></td></tr></tbody></table>",
        footnotes=["Note: a Measured at 23 °C; b Conditioned 50% RH."],
    )
    table1 = _tables(_blocks([t1]))[0]
    fmap1 = table1.table_grid_json["footnote_map"]
    assert set(fmap1) == {"a", "b"}
    assert "23 °C" in fmap1["a"]
    assert "50% RH" not in fmap1["a"]
    assert "50% RH" in fmap1["b"]
    assert "23 °C" not in fmap1["b"]

    # 2. Prefixed Chinese multi-marker block with symbols * and †
    t2 = _table(
        "<table><thead><tr><th>样品</th><th>数值</th></tr></thead>"
        "<tbody><tr><td>S1</td><td>65<sup>*</sup></td></tr>"
        "<tr><td>S2</td><td>72<sup>†</sup></td></tr></tbody></table>",
        footnotes=["注：* 干态测试；† 1.6 mm 厚度。"],
    )
    table2 = _tables(_blocks([t2]))[0]
    fmap2 = table2.table_grid_json["footnote_map"]
    assert set(fmap2) == {"*", "†"}
    assert "干态测试" in fmap2["*"]
    assert "1.6 mm" in fmap2["†"]

    # 3. Newline-separated multi-marker block
    t3 = _table(
        "<table><thead><tr><th>Sample</th><th>Method</th></tr></thead>"
        "<tbody><tr><td>S1</td><td>Tensile<sup>a</sup></td></tr>"
        "<tr><td>S2</td><td>Impact<sup>b</sup></td></tr></tbody></table>",
        footnotes=["a) ISO 527-2\nb) ISO 179-1eA"],
    )
    table3 = _tables(_blocks([t3]))[0]
    fmap3 = table3.table_grid_json["footnote_map"]
    assert set(fmap3) == {"a", "b"}
    assert "ISO 527-2" in fmap3["a"]
    assert "ISO 179-1eA" in fmap3["b"]

    # 4. Inline symbol markers without semicolon
    t4 = _table(
        "<table><thead><tr><th>Sample</th><th>Value</th></tr></thead>"
        "<tbody><tr><td>S1</td><td>65*</td></tr>"
        "<tr><td>S2</td><td>72†</td></tr></tbody></table>",
        footnotes=["* 23 °C † 50% RH"],
    )
    table4 = _tables(_blocks([t4]))[0]
    fmap4 = table4.table_grid_json["footnote_map"]
    assert set(fmap4) == {"*", "†"}
    assert "23 °C" in fmap4["*"]
    assert "50% RH" in fmap4["†"]

    # 5. Extended symbols (§, **, #, (a), a:, a.)
    t5 = _table(
        "<table><thead><tr><th>Sample</th><th>Value</th></tr></thead>"
        "<tbody><tr><td>S1</td><td>65<sup>§</sup></td></tr>"
        "<tr><td>S2</td><td>72<sup>**</sup></td></tr>"
        "<tr><td>S3</td><td>80<sup>c</sup></td></tr></tbody></table>",
        footnotes=["§ note one; ** note two; (c) note three"],
    )
    table5 = _tables(_blocks([t5]))[0]
    fmap5 = table5.table_grid_json["footnote_map"]
    assert set(fmap5) == {"§", "**", "c"}


def test_cross_table_footnote_isolation_stays_strict() -> None:
    payload = [
        _table(
            "<table><thead><tr><th>Sample</th><th>Strength</th></tr></thead>"
            "<tbody><tr><td>S1</td><td>65<sup>a</sup></td></tr></tbody></table>",
            y0=80,
            y1=200,
        ),
        {
            "type": "footnote",
            "text": "Note: a Table 1 note; b Table 2 note.",
            "page_idx": 0,
            "bbox": [40, 210, 500, 235],
            "page_size": PAGE,
        },
        _table(
            "<table><thead><tr><th>Sample</th><th>Modulus</th></tr></thead>"
            "<tbody><tr><td>S2</td><td>2400<sup>b</sup></td></tr></tbody></table>",
            y0=360,
            y1=480,
        ),
        {
            "type": "footnote",
            "text": "Note: Unmarked general note without matching marker.",
            "page_idx": 0,
            "bbox": [40, 490, 500, 515],
            "page_size": PAGE,
        },
        {
            "type": "footnote",
            "text": "Note: c Orphan note for nonexistent marker.",
            "page_idx": 0,
            "bbox": [40, 520, 500, 545],
            "page_size": PAGE,
        },
    ]
    tables = _tables(_blocks(payload))
    assert len(tables) == 2
    first, second = tables
    assert first.table_grid_json["footnote_map"] == {"a": "a Table 1 note"}
    assert "b" not in first.table_grid_json["footnote_map"]
    assert second.table_grid_json["footnote_map"] == {}
    assert second.linked_footnote_text in (None, "")


def test_grade_resolver_rejects_directions_and_placeholders_keeps_real_grades() -> None:
    paper_ctx = DocumentGradeContext(
        polymer_family="MULTI",
        doc_id="paper-7b",
        allow_sample_codes=True,
        scope_generic_samples_by_doc=True,
    )
    tds_ctx = DocumentGradeContext(
        polymer_family="PA66",
        doc_id="tds-7b",
        allow_sample_codes=False,
    )
    rejected = [
        "MD",
        "TD",
        "md",
        "td",
        "LD",
        "WD",
        "Machine Direction",
        "Transverse Direction",
        "longitudinal",
        "transverse",
        "parallel",
        "perpendicular",
        "Control",
        "Blank",
        "Reference",
        "Ref",
        "Baseline",
        "Average",
        "Mean",
        "N/A",
        "None",
        "Unknown",
        "对照组",
        "空白组",
        "横向",
        "纵向",
        "平行",
        "垂直",
    ]
    for label in rejected:
        for ctx in (paper_ctx, tds_ctx):
            res = resolve_or_create_grade_id(label, ctx, GradeStore())
            assert res.resolved is False, f"{label!r} should be rejected under {ctx}"
            assert res.grade_id is None
            assert res.failure_reason == "missing_grade_identifier"

    accepted_paper = ["Zytel 70G33L", "MD-PA66", "TD-500", "Control-PA66-GF30", "PLA", "PEEK"]
    for label in accepted_paper:
        res = resolve_or_create_grade_id(label, paper_ctx, GradeStore())
        assert res.resolved is True, f"{label!r} should be accepted under paper_ctx"
        assert res.grade_id is not None

    accepted_tds = ["Zytel 70G33L", "MD-PA66", "TD-500", "Control-PA66-GF30"]
    for label in accepted_tds:
        res = resolve_or_create_grade_id(label, tds_ctx, GradeStore())
        assert res.resolved is True, f"{label!r} should be accepted under tds_ctx"
        assert res.grade_id is not None


def test_m2_two_col_and_pm_pure_data_rows_are_invalid_headers() -> None:
    cases = [
        "<table><tbody><tr><td>tensile modulus</td><td>9.5 GPa<sup>1</sup></td></tr></tbody></table>",
        "<table><tr><td>Tensile Strength</td><td>185 MPa</td></tr></table>",
        "<table><tr><td>Tensile Strength</td><td>ISO 527</td><td>195 ± 5</td><td>MPa</td></tr></table>",
        "<table><tr><td>Tensile Strength</td><td>195 ± 5</td><td>MPa</td></tr></table>",
        "<table><tr><td>Tensile Strength</td><td>195 +/- 5</td><td>MPa</td></tr></table>",
        "<table><tr><td>Tensile Strength</td><td>190-200</td><td>MPa</td></tr></table>",
        "<table><tr><td>Aging time</td><td>24h</td></tr></table>",
    ]
    for html in cases:
        grid = parse_table_html(html)
        assert (grid["has_valid_header"], grid["header_row_count"]) == (False, 0), html


def test_m3_data_rows_never_swallowed_into_header_row_count() -> None:
    tables = [
        (
            (
                "<table><tr><td>Property</td><td>Value (MPa)</td></tr>"
                "<tr><td>Tensile Strength</td><td>195</td></tr>"
                "<tr><td>Flexural Strength</td><td>280</td></tr></table>"
            ),
            (True, 1),
        ),
        (
            (
                "<table><tr><td>性能</td><td>数值 (MPa)</td></tr>"
                "<tr><td>拉伸强度</td><td>195</td></tr>"
                "<tr><td>弯曲强度</td><td>280</td></tr></table>"
            ),
            (True, 1),
        ),
        (
            (
                "<table><tr><td>Property</td><td>Zytel 70G33L</td><td>Ultramid A3WG6</td></tr>"
                "<tr><td>Tensile Strength</td><td>195</td><td>180</td></tr></table>"
            ),
            (True, 1),
        ),
        (
            (
                "<table><tr><td>Grade</td><td>Tensile Strength (MPa)</td></tr>"
                "<tr><td>Zytel 70G33L</td><td>195 ± 5</td></tr></table>"
            ),
            (True, 1),
        ),
        (
            (
                "<table><tr><td>Property</td><td>Value</td></tr>"
                "<tr><td>Aging time</td><td>24h</td></tr></table>"
            ),
            (True, 1),
        ),
    ]
    for html, expected in tables:
        grid = parse_table_html(html)
        assert (grid["has_valid_header"], grid["header_row_count"]) == expected, html

    # Confirm _is_grade_header rejects number+unit tokens while keeping real grades.
    from polymer_kb.ingestion.table_grid import _is_grade_header

    for bad in ("100MPa", "10GPa", "20Hz", "100Hz", "10GHz", "12h", "24h", "12min", "50phr", "1000g/10min", "23°C"):
        assert _is_grade_header(bad) is False, bad
    for good in ("70G33L", "Zytel 70G33L", "70G30HSL", "3010N"):
        assert _is_grade_header(good) is True, good


def test_m4_hash_digits_rejected_and_comma_multi_markers_and_triple_star() -> None:
    from polymer_kb.ingestion.table_grid import (
        _extract_footnote_segments,
        _leading_marker,
        extract_footnote_markers,
    )

    assert _leading_marker("#304 stainless steel") is None
    assert _leading_marker("Note #2") is None
    assert _extract_footnote_segments("#304 stainless steel") == []
    assert extract_footnote_markers("#304 stainless steel") == []
    assert extract_footnote_markers("Note #2") == []
    assert extract_footnote_markers("185***") == ["***"]
    assert extract_footnote_markers("185##") == ["##"]
    assert _leading_marker("*** triple star note") == "***"
    assert _leading_marker("## double hash note") == "##"

    # Superscript comma-separated multi-marker links BOTH a and b.
    t_sup = _table(
        "<table><thead><tr><th>Sample</th><th>Value</th></tr></thead>"
        "<tbody><tr><td>S1</td><td>65<sup>a</sup></td></tr>"
        "<tr><td>S2</td><td>72<sup>b</sup></td></tr></tbody></table>",
        footnotes=["<sup>a, b</sup> Measured at 23 °C."],
    )
    table_sup = _tables(_blocks([t_sup]))[0]
    fmap_sup = table_sup.table_grid_json["footnote_map"]
    assert set(fmap_sup) == {"a", "b"}
    assert "23 °C" in fmap_sup["a"]
    assert "23 °C" in fmap_sup["b"]

    # Chinese prefixed comma-separated multi-marker links BOTH a and b.
    t_zh = _table(
        "<table><thead><tr><th>样品</th><th>数值</th></tr></thead>"
        "<tbody><tr><td>S1</td><td>65<sup>a</sup></td></tr>"
        "<tr><td>S2</td><td>72<sup>b</sup></td></tr></tbody></table>",
        footnotes=["注: a, b 均在23℃下测试。"],
    )
    table_zh = _tables(_blocks([t_zh]))[0]
    fmap_zh = table_zh.table_grid_json["footnote_map"]
    assert set(fmap_zh) == {"a", "b"}
    assert "23℃" in fmap_zh["a"]
    assert "23℃" in fmap_zh["b"]

    # Bare comma-separated multi-marker links BOTH a and b.
    t_bare = _table(
        "<table><thead><tr><th>Sample</th><th>Value</th></tr></thead>"
        "<tbody><tr><td>S1</td><td>65<sup>a</sup></td></tr>"
        "<tr><td>S2</td><td>72<sup>b</sup></td></tr></tbody></table>",
        footnotes=["a, b Measured at 23 °C."],
    )
    table_bare = _tables(_blocks([t_bare]))[0]
    fmap_bare = table_bare.table_grid_json["footnote_map"]
    assert set(fmap_bare) == {"a", "b"}


def test_bonus_extended_non_grade_tokens_and_bare_angles() -> None:
    paper_ctx = DocumentGradeContext(
        polymer_family="MULTI",
        doc_id="paper-7b-bonus",
        allow_sample_codes=True,
        scope_generic_samples_by_doc=True,
    )
    for token in (
        "cd",
        "CD",
        "zd",
        "nd",
        "rd",
        "ed",
        "md/td",
        "MD-TD",
        "n/d",
        "TBD",
        "NR",
        "NC",
        "NF",
        "NS",
        "CV",
        "RSD",
        "90°",
        "45°",
        "±45°",
        "-45°",
    ):
        res = resolve_or_create_grade_id(token, paper_ctx, GradeStore())
        assert res.resolved is False, token
        assert res.failure_reason == "missing_grade_identifier"

