"""Continuation merges, header detection, and page-local footnotes (PRD §6.1)."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from polymer_kb.domain.identity import compute_block_id
from polymer_kb.ingestion import (
    bind_page_footnotes,
    build_parsed_blocks,
    extract_footnote_markers,
    parse_table_html,
)

DOC = "doc_zytel"
RUN = "parse-s2-01"
PAGE = [600, 800]
HEADER_ROW = (
    "<thead><tr><th>Property</th><th>Standard</th><th>Value</th><th>Unit</th></tr></thead>"
)
TENSILE_ROW = "<tr><td>Tensile Strength</td><td>ISO 527</td><td>185</td><td>MPa</td></tr>"


def _box(page_idx: int, y0: float, y1: float) -> list[float]:
    return [40, y0, 560, y1]


def _table(
    page_idx: int,
    html: str,
    *,
    y0: float = 80,
    y1: float = 240,
    caption: str | None = None,
    footnotes: list[str] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "type": "table",
        "page_idx": page_idx,
        "bbox": _box(page_idx, y0, y1),
        "page_size": PAGE,
        "table_body": html,
    }
    if caption is not None:
        item["table_caption"] = [caption]
    if footnotes is not None:
        item["table_footnote"] = footnotes
    return item


def _blocks(payload: list[dict[str, Any]], **kwargs: Any) -> list[Any]:
    return build_parsed_blocks(DOC, RUN, payload, **kwargs)


def _tables(blocks: list[Any]) -> list[Any]:
    return [block for block in blocks if block.block_type == "table"]


def _html_with_header(body_rows: str) -> str:
    return f"<table>{HEADER_ROW}<tbody>{body_rows}</tbody></table>"


def test_data_row_is_not_a_header_even_with_numbers_or_th() -> None:
    bare = f"<table><tbody>{TENSILE_ROW}</tbody></table>"
    headed = (
        "<table><thead><tr><td>Tensile Strength</td><td>ISO 527</td>"
        "<td>185</td><td>MPa</td></tr></thead></table>"
    )
    th_row = (
        "<table><tr><th>Tensile Strength</th><th>ISO 527</th>"
        "<th>185</th><th>MPa</th></tr></table>"
    )
    for html in (bare, headed, th_row):
        grid = parse_table_html(html)
        assert grid["has_valid_header"] is False
        assert grid["header_row_count"] == 0
        assert grid["cells"][0][0]["text"] == "Tensile Strength"
        assert grid["cells"][0][0]["col_headers"] == []
        assert grid["cells"][0][2]["text"] == "185"
        assert grid["cells"][0][2]["col_headers"] == []


def test_semantic_header_and_explicit_header_rows_are_valid() -> None:
    semantic = (
        "<table><tr><td>Property</td><td>Standard</td><td>Value</td><td>Unit</td></tr>"
        f"{TENSILE_ROW}</table>"
    )
    chinese = (
        "<table><tr><td>属性</td><td>测试方法</td><td>典型值</td><td>单位</td></tr>"
        "<tr><td>拉伸强度</td><td>ISO 527</td><td>185</td><td>MPa</td></tr></table>"
    )
    grades = "<table><tr><td>Property</td><td>70G33L</td><td>70G30HSL</td></tr></table>"
    for html in (semantic, chinese, grades, _html_with_header(TENSILE_ROW)):
        grid = parse_table_html(html)
        assert grid["has_valid_header"] is True
        assert grid["header_row_count"] >= 1


def test_semantic_table_does_not_promote_the_tensile_row() -> None:
    grid = parse_table_html(
        "<table><tr><td>Property</td><td>Standard</td><td>Value</td><td>Unit</td></tr>"
        f"{TENSILE_ROW}</table>"
    )
    assert grid["header_row_count"] == 1
    value = grid["cells"][1][2]
    assert value["text"] == "185"
    assert value["col_headers"] == ["Value"]
    assert "Tensile Strength" in value["row_headers"]
    assert "ISO 527" in value["row_headers"]
    assert "MPa" in value["row_headers"]


def test_rowspan_and_colspan_build_layered_col_headers() -> None:
    grid = parse_table_html(
        "<table><thead>"
        "<tr><th rowspan='2'>Property</th><th colspan='2'>Mechanical</th>"
        "<th>Thermal</th></tr>"
        "<tr><th>Dry</th><th>Cond</th><th>HDT</th></tr>"
        "</thead><tbody><tr><td>Tensile Strength</td><td>185<sup>1</sup></td>"
        "<td>120</td><td>250</td></tr></tbody></table>"
    )
    assert grid["has_valid_header"] is True
    assert grid["header_row_count"] == 2
    assert grid["num_cols"] == 4
    assert grid["num_rows"] == 3
    value = grid["cells"][2][1]
    assert value["text"] == "185"
    assert value["footnote_markers"] == ["1"]
    assert value["col_headers"] == ["Mechanical", "Dry"]
    assert value["row_headers"] == ["Tensile Strength"]
    assert grid["cells"][2][2]["col_headers"] == ["Mechanical", "Cond"]
    assert grid["cells"][0][0]["text"] == "Property"
    assert grid["cells"][1][0]["text"] == "Property"


@pytest.mark.parametrize(
    ("marker", "caption"),
    [
        ("continued", "continued"),
        ("cont.", "Table 1 cont."),
        ("续表", "续表"),
        ("（续）", "（续）"),
        ("(续)", "(续)"),
        ("cont'd", "cont'd"),
    ],
)
def test_explicit_continuation_merges_and_drops_repeated_header(marker: str, caption: str) -> None:
    payload = [
        _table(0, _html_with_header("<tr><td>Flexural Modulus</td><td>ISO 178</td><td>9000</td><td>MPa</td></tr>")),
        _table(
            1,
            _html_with_header("<tr><td>HDT</td><td>ISO 75</td><td>250</td><td>°C</td></tr>"),
            caption=caption,
        ),
    ]
    tables = _tables(_blocks(payload))
    assert len(tables) == 1
    table = tables[0]
    assert table.is_cross_page_merged is True
    assert table.page_span == [1, 2]
    assert len(table.bbox) == 2
    assert table.safe_deferral is False
    grid = table.table_grid_json
    assert grid["has_valid_header"] is True
    assert grid["header_row_count"] == 1
    assert grid["num_rows"] == 3
    assert [row[0]["text"] for row in grid["cells"]] == ["Property", "Flexural Modulus", "HDT"]
    assert table.content_html.count(">Property<") == 1
    audit = table.merge_audit_json
    assert audit["reason"] == "explicit_continuation_marker"
    assert audit["deduped_header_rows"] == 1
    assert audit["pages"] == [1, 2]
    assert marker in audit["marker"] or audit["marker"] == marker


def test_same_header_template_is_not_continuation_evidence() -> None:
    payload = [
        _table(0, _html_with_header("<tr><td>Tensile Strength</td><td>ISO 527</td><td>180</td><td>MPa</td></tr>")),
        _table(1, _html_with_header("<tr><td>HDT</td><td>ISO 75</td><td>250</td><td>°C</td></tr>")),
    ]
    for enabled in (False, True):
        tables = _tables(_blocks(payload, enable_headerless_table_merge=enabled))
        assert len(tables) == 2
        assert all(table.is_cross_page_merged is False for table in tables)
        assert tables[1].table_grid_json["cells"][1][0]["text"] == "HDT"
        assert "HDT" not in tables[0].content_text


def test_headerless_next_page_is_not_merged_and_is_deferred() -> None:
    payload = [
        _table(0, _html_with_header("<tr><td>Flexural Modulus</td><td>ISO 178</td><td>9000</td><td>MPa</td></tr>")),
        _table(1, f"<table><tbody>{TENSILE_ROW}</tbody></table>"),
    ]
    tables = _tables(_blocks(payload))
    assert len(tables) == 2
    assert all(table.is_cross_page_merged is False for table in tables)
    deferred = tables[1]
    assert deferred.table_grid_json["has_valid_header"] is False
    assert deferred.table_grid_json["cells"][0][0]["text"] == "Tensile Strength"
    assert deferred.table_grid_json["cells"][0][2]["text"] == "185"
    assert deferred.safe_deferral is True
    assert deferred.deferral_reason == "headerless_table_unmerged"
    assert tables[0].safe_deferral is False
    assert tables[0].table_grid_json["has_valid_header"] is True


def test_headerless_merge_flag_appends_a_headerless_next_page() -> None:
    payload = [
        _table(0, _html_with_header("<tr><td>Flexural Modulus</td><td>ISO 178</td><td>9000</td><td>MPa</td></tr>")),
        _table(1, f"<table><tbody>{TENSILE_ROW}</tbody></table>"),
    ]
    tables = _tables(_blocks(payload, enable_headerless_table_merge=True))
    assert len(tables) == 1
    table = tables[0]
    assert table.is_cross_page_merged is True
    assert table.merge_audit_json["reason"] == "headerless_table_merge"
    assert table.table_grid_json["has_valid_header"] is True
    assert table.safe_deferral is False
    assert [row[0]["text"] for row in table.table_grid_json["cells"]] == [
        "Property",
        "Flexural Modulus",
        "Tensile Strength",
    ]
    assert table.table_grid_json["cells"][2][2]["col_headers"] == ["Value"]


@pytest.mark.parametrize(
    ("prev_caption", "next_caption"),
    [
        (
            "Table 1. Mechanical Properties",
            "Table 1. Mechanical Properties (continued)",
        ),
        ("表 1 环氧树脂力学性能", "表 1 环氧树脂力学性能（续）"),
    ],
)
def test_descriptive_continuation_caption_merges(prev_caption: str, next_caption: str) -> None:
    payload = [
        _table(
            0,
            _html_with_header(
                "<tr><td>Flexural Modulus</td><td>ISO 178</td><td>9000</td><td>MPa</td></tr>"
            ),
            caption=prev_caption,
        ),
        _table(
            1,
            _html_with_header("<tr><td>HDT</td><td>ISO 75</td><td>250</td><td>°C</td></tr>"),
            caption=next_caption,
        ),
    ]
    tables = _tables(_blocks(payload))
    assert len(tables) == 1
    table = tables[0]
    assert table.is_cross_page_merged is True
    assert table.merge_audit_json["reason"] == "explicit_continuation_marker"
    assert table.table_grid_json["header_row_count"] == 1
    assert [row[0]["text"] for row in table.table_grid_json["cells"]] == [
        "Property",
        "Flexural Modulus",
        "HDT",
    ]
    assert table.content_html.count(">Property<") == 1


def test_conflicting_table_number_refuses_continuation_caption() -> None:
    payload = [
        _table(
            0,
            _html_with_header(
                "<tr><td>Flexural Modulus</td><td>ISO 178</td><td>9000</td><td>MPa</td></tr>"
            ),
            caption="Table 1",
        ),
        _table(
            1,
            _html_with_header("<tr><td>HDT</td><td>ISO 75</td><td>250</td><td>°C</td></tr>"),
            caption="Table 2 (continued)",
        ),
    ]
    tables = _tables(_blocks(payload))
    assert len(tables) == 2
    assert all(table.is_cross_page_merged is False for table in tables)
    assert tables[1].table_grid_json["cells"][1][0]["text"] == "HDT"
    assert "HDT" not in tables[0].content_text


def test_body_sentence_with_continued_interrupts_merge() -> None:
    payload = [
        _table(
            0,
            _html_with_header(
                "<tr><td>Flexural Modulus</td><td>ISO 178</td><td>9000</td><td>MPa</td></tr>"
            ),
            caption="Table 1. Mechanical Properties",
        ),
        {
            "type": "text",
            "text": "The experiment continued for 24 hours.",
            "page_idx": 1,
            "bbox": _box(1, 40, 70),
            "page_size": PAGE,
        },
        _table(
            1,
            _html_with_header("<tr><td>HDT</td><td>ISO 75</td><td>250</td><td>°C</td></tr>"),
            caption="Table 1. Mechanical Properties (continued)",
            y0=90,
        ),
    ]
    tables = _tables(_blocks(payload))
    assert len(tables) == 2
    assert all(table.is_cross_page_merged is False for table in tables)


def test_heading_between_pages_blocks_merge() -> None:
    payload = [
        _table(0, _html_with_header("<tr><td>Flexural Modulus</td><td>ISO 178</td><td>9000</td><td>MPa</td></tr>")),
        {
            "type": "text",
            "text": "Thermal properties",
            "text_level": 1,
            "page_idx": 1,
            "bbox": _box(1, 40, 70),
            "page_size": PAGE,
        },
        _table(
            1,
            _html_with_header("<tr><td>HDT</td><td>ISO 75</td><td>250</td><td>°C</td></tr>"),
            caption="continued",
            y0=90,
        ),
    ]
    tables = _tables(_blocks(payload))
    assert len(tables) == 2
    assert all(table.is_cross_page_merged is False for table in tables)


def test_multiplication_stars_are_not_footnote_markers() -> None:
    for text in ("E = F * L", "2 * 10^5", "Ohm*cm", "1.2*10^4", "E=F*L"):
        assert extract_footnote_markers(text) == []
    assert extract_footnote_markers("185*") == ["*"]
    assert extract_footnote_markers("see [2] and a)") == ["2", "a"]
    assert extract_footnote_markers("Yield 1)") == ["1"]
    assert extract_footnote_markers("limit †") == ["†"]
    grid = parse_table_html("<table><tr><td>185<sup>1</sup></td><td>E = F * L</td></tr></table>")
    assert grid["cells"][0][0]["text"] == "185"
    assert grid["cells"][0][0]["footnote_markers"] == ["1"]
    assert grid["cells"][0][1]["footnote_markers"] == []


def test_same_page_footnotes_do_not_cross_tables_or_bind_formula_stars() -> None:
    table_one = (
        "<table><thead><tr><th>Property</th><th>Standard</th><th>Value</th><th>Unit</th></tr></thead>"
        "<tbody><tr><td>Flexural Strength 1)</td><td>ISO 178</td><td>200</td><td>MPa</td></tr></tbody></table>"
    )
    table_two = (
        "<table><thead><tr><th>Property</th><th>Expression</th><th>Value</th><th>Unit</th></tr></thead>"
        "<tbody><tr><td>Modulus</td><td>E = F * L</td><td>2 * 10^5</td>"
        "<td>Ohm*cm</td></tr>"
        "<tr><td>Resistivity</td><td>1.2*10^4</td><td>4.0</td><td>Ohm*cm</td></tr>"
        "</tbody></table>"
    )
    payload = [
        _table(0, table_one, y0=80, y1=200),
        {
            "type": "footnote",
            "text": "1) Applies to table 1 only.",
            "page_idx": 0,
            "bbox": _box(0, 210, 240),
            "page_size": PAGE,
        },
        _table(0, table_two, y0=400, y1=560),
        {
            "type": "formula",
            "text": "E = F * L",
            "page_idx": 0,
            "bbox": _box(0, 570, 600),
            "page_size": PAGE,
        },
        {
            "type": "footnote",
            "text": "* Not a product.",
            "page_idx": 0,
            "bbox": _box(0, 640, 670),
            "page_size": PAGE,
        },
    ]
    blocks = _blocks(payload)
    tables = _tables(blocks)
    assert len(tables) == 2
    assert all(table.page_no == 1 for table in tables)
    assert all(table.is_cross_page_merged is False for table in tables)
    first, second = tables
    assert "Applies to table 1 only." in (first.linked_footnote_text or "")
    assert first.table_grid_json["footnote_map"].get("1", "").startswith("1)")
    assert second.linked_footnote_text in (None, "")
    assert second.table_grid_json["footnote_map"] == {}
    assert "Applies to table 1 only." not in (second.linked_footnote_text or "")
    for row in second.table_grid_json["cells"]:
        for cell in row:
            assert "*" not in cell["footnote_markers"]
            assert cell["footnote_markers"] == []
    formula = next(block for block in blocks if block.block_type == "formula")
    assert extract_footnote_markers(formula.content_latex or "") == []
    assert formula.linked_footnote_text in (None, "")


def test_build_parsed_blocks_ids_stay_stable_and_keep_linked_footnotes() -> None:
    payload = [
        _table(
            0,
            "<table><thead><tr><th>Property</th><th>Value</th><th>Unit</th></tr></thead>"
            "<tbody><tr><td>Tensile Strength</td><td>185<sup>1</sup></td><td>MPa</td></tr></tbody></table>",
            y0=100,
            y1=280,
            footnotes=["1) Measured dry-as-molded at 23 C."],
        )
    ]
    first = _blocks(payload)
    second = _blocks(copy.deepcopy(payload))
    assert [block.block_id for block in first] == [block.block_id for block in second]
    assert [block.reading_order_idx for block in first] == list(range(len(first)))
    table = _tables(first)[0]
    footnote = next(block for block in first if block.block_type == "footnote")
    expected = compute_block_id(DOC, table.page_no, "table", table.content_html or "", table.bbox)
    assert table.block_id == expected
    assert len(table.block_id) <= 110
    assert len(table.content_hash) == 64
    assert table.content_hash == second[0].content_hash if second[0].block_type == "table" else table.content_hash
    assert "Measured dry-as-molded at 23 C." in (table.linked_footnote_text or "")
    assert footnote.block_id in table.linked_footnote_ids
    assert table.table_grid_json["cells"][1][1]["footnote_markers"] == ["1"]
    assert table.table_grid_json["footnote_map"]["1"].startswith("1)")

    extra = {
        "type": "text",
        "text": "Unrelated introductory sentence.",
        "page_idx": 0,
        "bbox": [40, 20, 400, 50],
        "page_size": PAGE,
    }
    inserted = _blocks([extra, *copy.deepcopy(payload)])
    inserted_table = _tables(inserted)[0]
    assert inserted_table.block_id == table.block_id
    assert inserted_table.linked_footnote_text == table.linked_footnote_text


def test_middle_json_maps_heading_table_and_footnote() -> None:
    payload = {
        "pdf_info": [
            {
                "page_idx": 0,
                "page_size": PAGE,
                "para_blocks": [
                    {
                        "type": "title",
                        "bbox": [40, 40, 300, 70],
                        "lines": [{"spans": [{"type": "text", "content": "Mechanical"}]}],
                    },
                    {
                        "type": "table",
                        "bbox": [40, 90, 520, 220],
                        "blocks": [
                            {
                                "type": "table_body",
                                "bbox": [40, 90, 520, 200],
                                "lines": [
                                    {
                                        "spans": [
                                            {
                                                "type": "table",
                                                "html": (
                                                    "<table><tr><th>Property</th><th>Value</th>"
                                                    "<th>Unit</th></tr><tr><td>Density 1)</td>"
                                                    "<td>1.14</td><td>g/cm3</td></tr></table>"
                                                ),
                                            }
                                        ]
                                    }
                                ],
                            },
                            {
                                "type": "table_footnote",
                                "bbox": [40, 205, 400, 225],
                                "lines": [{"spans": [{"type": "text", "content": "1) ISO 1183"}]}],
                            },
                        ],
                    },
                ],
            }
        ]
    }
    blocks = _blocks(payload)
    heading = next(block for block in blocks if block.block_type == "heading")
    table = _tables(blocks)[0]
    assert heading.content_text == "Mechanical"
    assert table.section_path == "Mechanical"
    assert table.table_grid_json["has_valid_header"] is True
    assert "ISO 1183" in (table.linked_footnote_text or "")
    assert table.bbox[0]["page_size"] == [600.0, 800.0]


def test_bind_page_footnotes_uses_the_nearest_table_above() -> None:
    from types import SimpleNamespace

    def _anchor(page: int, y0: float, y1: float, markers: list[str], key: str) -> SimpleNamespace:
        return SimpleNamespace(
            page_no=page,
            bbox=[{"page": page, "coords": [0, y0, 10, y1]}],
            table_grid_json={
                "has_valid_header": True,
                "header_row_count": 0,
                "num_rows": 1,
                "num_cols": 1,
                "cells": [
                    [
                        {
                            "text": "x",
                            "row_headers": [],
                            "col_headers": [],
                            "footnote_markers": markers,
                        }
                    ]
                ],
                "footnote_map": {},
            },
            linked_footnote_ids=[],
            linked_footnote_text=None,
            source_key=key,
            block_type="table",
        )

    upper = _anchor(1, 100, 200, ["1"], "t1")
    lower = _anchor(1, 400, 500, ["2"], "t2")
    between = SimpleNamespace(
        page_no=1,
        bbox=[{"page": 1, "coords": [0, 250, 10, 270]}],
        content_text="1) Between the tables.",
        source_key="fn-between",
        block_type="footnote",
        forced_table_key=None,
    )
    below = SimpleNamespace(
        page_no=1,
        bbox=[{"page": 1, "coords": [0, 530, 10, 550]}],
        content_text="2) Under table 2.",
        source_key="fn-below",
        block_type="footnote",
        forced_table_key=None,
    )
    bind_page_footnotes([upper, lower], [below, between])
    assert upper.linked_footnote_ids == ["fn-between"]
    assert "Between the tables." in upper.linked_footnote_text
    assert lower.linked_footnote_ids == ["fn-below"]
    assert "Between the tables." not in (lower.linked_footnote_text or "")
