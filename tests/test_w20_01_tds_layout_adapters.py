"""Tests for Wave 20 Slice 1: multi-layout OEM TDS layout adapters.

Includes:
- Pure synthetic fixture tests (always run even without ``data/parsed_cache``)
  covering strict ``doc_type == "TDS"`` gating, ``block_id`` stability, all 7
  pluggable adapters, plaintext KV extraction, and ``table_grid.py`` OEM units.
- End-to-end offline real-cache regression tests against flagship OEM TDS PDFs
  when ``data/parsed_cache`` is present locally (gracefully skipped otherwise).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from polymer_kb.ingestion.block_builder import build_parsed_blocks
from polymer_kb.ingestion.table_grid import parse_table_html
from polymer_kb.ingestion.tds_layout_adapters import (
    TDSLayoutAdapter,
    apply_tds_stage_a,
    apply_tds_stage_b,
    default_stage_a_adapters,
    default_stage_b_adapters,
    extract_tds_plaintext_kv_tables,
)

_CACHE_ROOT = Path(__file__).resolve().parents[1] / "data" / "parsed_cache"

_FLAGSHIP_SHAS: dict[str, str] = {
    "celanese_fortron_1140l4": "56bfc61160185a32344216ead81fb1248f28e421c300c28e75a0505a9a456c26",
    "crastin_s600f20": "3ee78a7aced599bc618c21e87cfc29846a1b2a2cd2dd5c9d422b43b6eb4b6b53",
    "delrin_500p_nc010": "6a81157c55bea0669b7d07da95a876b0d980f8788ebbbb0b72bbf9ba886b4142",
    "dupont_zytel_fr50_pa66": "aa29239980edfd0a9481ebe7fbe62f0b224d158e2ba88b9d7c74e2fc6b64d221",
    "ems_grilamid_l25_pa12": "ac0ef2fb2362e0c695a84697d52d48f296ebb33451d0acf74e174dd48e19ecf4",
    "huntsman_araldite_2014_1": "50ec4969eca615808a8a92b6c81689b0854f7acee1ee64dad381a11865ea5520",
    "huntsman_araldite_ly556_aradur22962": "41942931c3ac37323c9be815483fce7598758e98359ad4307e677d42a9f2a348",
    "huntsman_araldite_ly556_xb3473": "b1f74d2f04874963904cf8d3c6144a947ccefbf51fdefb29c2b09e74c7dc4924",
    "victrex_peek_450g": "709732a3cb5820de3aa4faed26f80d316a0a3181f0c63b481f1fba3d3fd5ed73",
    "dupont_vespel_sp1_pi": "67fc36105c13028f9c208e8715f180c4b9bf90a62e324ec8e6eb05fa52e176b6",
    "ems_grivory_ht2v5h_ppa": "de5a03b2d2d10013b2ac35cd14d71f1e25bc962fbe2df7029129e35dba1ed30a",
}


def _load_cached_content_list(name: str) -> tuple[str, list[dict[str, Any]]]:
    sha = _FLAGSHIP_SHAS[name]
    sha_dir = _CACHE_ROOT / sha
    if not sha_dir.exists():
        pytest.skip(f"parsed_cache missing for {name} ({sha[:12]})")
    for sub in sha_dir.iterdir():
        if sub.is_dir():
            jf = next((p for p in sub.iterdir() if p.suffix == ".json" and "content_list" in p.name), None)
            if jf is not None:
                return sha, json.loads(jf.read_text(encoding="utf-8"))
    pytest.skip(f"content_list json missing for {name}")


def _tbl_item(html_body: str, page_idx: int = 0, caption: list[str] | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {
        "type": "table",
        "page_idx": page_idx,
        "table_body": html_body,
    }
    if caption:
        item["table_caption"] = caption
    return item


# ---------------------------------------------------------------------------
# Protocol & strict gating tests
# ---------------------------------------------------------------------------


def test_default_adapters_conform_to_protocol() -> None:
    stage_a = default_stage_a_adapters()
    stage_b = default_stage_b_adapters()
    assert len(stage_a) == 5
    assert len(stage_b) == 2
    for adapter in (*stage_a, *stage_b):
        assert isinstance(adapter, TDSLayoutAdapter)
        assert adapter.stage in {"A", "B"}
        assert adapter.name


def test_paper_doc_type_is_strictly_gated_no_op() -> None:
    payload = [
        _tbl_item(
            "<table>"
            "<tr><td colspan='3'>MATERIAL PROPERTIES</td></tr>"
            "<tr><td>Property</td><td>Value Unit</td><td>Test Standard</td></tr>"
            "<tr><td>Density</td><td>1650 kg/m3</td><td>ISO 1183</td></tr>"
            "</table>"
        ),
        _tbl_item("<table><tbody></tbody></table>", page_idx=1),
    ]
    blocks_default = build_parsed_blocks("doc1", "r1", payload)
    blocks_paper = build_parsed_blocks("doc1", "r1", payload, doc_type="PAPER")
    assert [b.block_id for b in blocks_default] == [b.block_id for b in blocks_paper]
    t0 = blocks_paper[0]
    assert t0.table_grid_json is not None
    assert "header_inferred_by" not in t0.table_grid_json
    assert "stripped_banner_rows" not in t0.table_grid_json
    t1 = blocks_paper[1]
    assert t1.table_grid_json is not None
    assert "mineru_empty_table" not in t1.table_grid_json
    assert apply_tds_stage_a(blocks_paper, doc_type="PAPER") == []
    assert apply_tds_stage_b(blocks_paper, doc_type="PAPER") is blocks_paper
    assert extract_tds_plaintext_kv_tables(blocks_paper, doc_type="PAPER") == []


# ---------------------------------------------------------------------------
# Stage A synthetic tests
# ---------------------------------------------------------------------------


def test_empty_table_and_non_property_blacklist() -> None:
    payload = [
        _tbl_item("<table><tbody></tbody></table>", page_idx=0),
        _tbl_item(
            "<table><tr><td>Personal hygiene</td><td>Personal hygiene</td></tr>"
            "<tr><td>protective clothing</td><td>yes</td></tr></table>",
            page_idx=0,
        ),
        _tbl_item(
            "<table><tr><td>Storage</td><td>Keep dry in sealed bags.</td></tr>"
            "<tr><td>Handling precautions</td><td>Wear gloves.</td></tr></table>",
            page_idx=1,
        ),
        _tbl_item(
            "<table><tr><td>Desiccant dryer</td><td>Desiccant dryer</td></tr>"
            "<tr><td>Temperature:</td><td>max. 80°C</td></tr></table>",
            page_idx=1,
        ),
    ]
    blocks = build_parsed_blocks("doc_bl", "r1", payload, doc_type="TDS")
    tables = [b for b in blocks if b.block_type == "table"]
    assert tables[0].table_grid_json["mineru_empty_table"] is True
    assert tables[1].table_grid_json["non_property_table"] is True
    assert tables[1].table_grid_json["blacklist_reason"] == "personal_hygiene"
    assert tables[2].table_grid_json["non_property_table"] is True
    assert tables[2].table_grid_json["blacklist_reason"] == "storage"
    assert tables[3].table_grid_json["non_property_table"] is True
    assert tables[3].table_grid_json["blacklist_reason"] == "drying"


def test_colspan_banner_strip_and_section_context() -> None:
    html = (
        "<table>"
        "<tr><td colspan='4'>MATERIAL PROPERTIES</td></tr>"
        "<tr><td></td><td>CONDITIONS</td><td>TEST METHOD</td><td>TYPICAL VALUE</td></tr>"
        "<tr><td colspan='4'>Mechanical Data</td></tr>"
        "<tr><td>Tensile Strength</td><td>Yield, 23°C</td><td>ISO 527</td><td>98</td></tr>"
        "<tr><td>Charpy Impact</td><td>Unnotched, 23°C</td><td>ISO 179/1U</td><td>n/b</td></tr>"
        "<tr><td colspan='4'>Thermal Data</td></tr>"
        "<tr><td>Melting Point</td><td>DSC</td><td>ISO 11357</td><td>343</td></tr>"
        "</table>"
    )
    payload = [_tbl_item(html)]
    paper_blocks = build_parsed_blocks("doc_v", "r1", payload, doc_type="PAPER")
    tds_blocks = build_parsed_blocks("doc_v", "r1", payload, doc_type="TDS")

    t = tds_blocks[0]
    assert t.block_id == paper_blocks[0].block_id
    assert t.content_html == paper_blocks[0].content_html
    g = t.table_grid_json
    assert g["has_valid_header"] is True
    assert g["header_row_count"] == 2
    assert g["header_inferred_by"] == "colspan_banner_strip"
    assert g["stripped_banner_rows"][0]["text"] == "MATERIAL PROPERTIES"
    assert [s["section"] for s in g["section_banners"]] == ["Mechanical Data", "Thermal Data"]
    assert g["cells"][3][3]["row_section_context"] == "Mechanical Data"
    assert g["cells"][6][3]["row_section_context"] == "Thermal Data"
    assert g["qualitative_no_break"][0]["canonical"] == "NO_BREAK"


def test_compound_english_header_does_not_promote_bare_banner() -> None:
    good = _tbl_item(
        "<table>"
        "<tr><td>Physical properties</td><td>Value Unit</td><td>Test Standard</td></tr>"
        "<tr><td>Density</td><td>1650 kg/m3</td><td>ISO 1183</td></tr>"
        "</table>"
    )
    bad = _tbl_item(
        "<table>"
        "<tr><td colspan='3'>Physical properties</td></tr>"
        "<tr><td>Foo</td><td>Bar</td><td>Baz</td></tr>"
        "</table>",
        page_idx=2,
    )
    blocks = build_parsed_blocks("doc_c", "r1", [good, bad], doc_type="TDS")
    assert blocks[0].table_grid_json["has_valid_header"] is True
    assert blocks[0].table_grid_json["header_inferred_by"] == "compound_en_tds_header"
    assert blocks[1].table_grid_json["has_valid_header"] is False


def test_campus_schema_dual_slash_and_no_break_and_table_grid_units() -> None:
    # Verifies table_grid.py OEM units eliminate false-positive headers
    zytel_row_grid = parse_table_html(
        "<table>"
        "<tr><td>CLTE</td><td>21/*</td><td>E-6/K</td><td>ISO 11359-1/-2</td></tr>"
        "<tr><td>Volume resistivity</td><td>&gt;1E13/2.7E10</td><td>Ohm.m</td><td>IEC 62631-3-1</td></tr>"
        "<tr><td>Charpy impact</td><td>$24^{[4]}/22$</td><td>kJ m-2</td><td>ISO 179/1eA</td></tr>"
        "</table>"
    )
    assert zytel_row_grid["has_valid_header"] is False

    grivory_grid = parse_table_html(
        "<table>"
        "<tr><td>Dielectric strength</td><td></td><td>IEC 60243-1</td><td>kV/mm</td><td>dry cond.</td><td>38 38</td></tr>"
        "</table>"
    )
    assert grivory_grid["has_valid_header"] is False

    payload = [
        _tbl_item(
            "<table>"
            "<tr><td colspan='4'>Product information</td></tr>"
            "<tr><td>CLTE</td><td>21/*</td><td>E-6/K</td><td>ISO 11359-1/-2</td></tr>"
            "<tr><td>Volume resistivity</td><td>&gt;1E13/2.7E10</td><td>Ohm.m</td><td>IEC 62631-3-1</td></tr>"
            "<tr><td>Water absorption</td><td>0.6[5]/*</td><td>%</td><td>ISO 62</td></tr>"
            "<tr><td>Charpy impact</td><td>N $kJ/m^2$</td><td>kJ/m2</td><td>ISO 179/1eU</td></tr>"
            "</table>"
        )
    ]
    blocks = build_parsed_blocks("doc_cam", "r1", payload, doc_type="TDS")
    g = blocks[0].table_grid_json
    assert g["has_valid_header"] is True
    assert g["header_inferred_by"] == "campus_schema"
    assert g["synthetic_col_headers"][0] == "Property"
    assert g["synthetic_col_headers"][3] == "Test Standard"
    assert len(g["dual_state_slash_values"]) >= 3
    vr = next(d for d in g["dual_state_slash_values"] if "Volume resistivity" in d["property"])
    assert vr["dry"] == ">1E13"
    assert vr["cond"] == "2.7E10"
    assert len(g["qualitative_no_break"]) == 1


def test_concatenated_value_guard_flags_si_us_and_parallel_normal() -> None:
    payload = [
        _tbl_item(
            "<table>"
            "<thead><tr><th>Property</th><th>Temp</th><th>ASTM</th><th>Units</th><th>Typical</th></tr></thead>"
            "<tbody>"
            "<tr><td>Tensile Strength</td><td>23 °C (73 °F)260 °C (500 °F)</td><td>D-1708</td><td>MPa (ksi)</td><td>86.2 (12.5)41.4 (6.0)</td></tr>"
            "<tr><td>Strain at Break</td><td>23 °C</td><td>D-1708</td><td>%</td><td>7.56.0</td></tr>"
            "</tbody></table>"
        ),
        _tbl_item(
            "<table>"
            "<thead><tr><th>Property</th><th>Dir</th><th>ISO</th><th>Unit</th><th>Value</th></tr></thead>"
            "<tbody>"
            "<tr><td>Stress at yield</td><td>Parallel Normal</td><td>ISO 527-3</td><td>MPa</td><td>3535</td></tr>"
            "<tr><td>Strain at break</td><td>Parallel Normal</td><td>ISO 527-3</td><td>%</td><td>850900</td></tr>"
            "</tbody></table>",
            page_idx=1,
        ),
    ]
    blocks = build_parsed_blocks("doc_cat", "r1", payload, doc_type="TDS")
    t0, t1 = [b for b in blocks if b.block_type == "table"]
    assert len(t0.table_grid_json["suspected_concatenated_values"]) >= 3
    assert t0.merge_audit_json["suspected_concatenated_values"]
    assert len(t1.table_grid_json["suspected_concatenated_values"]) == 2


# ---------------------------------------------------------------------------
# Stage B synthetic tests
# ---------------------------------------------------------------------------


def test_same_page_merge_and_blacklist_refusal_and_running_header_bypass() -> None:
    payload = [
        {"type": "text", "text": "Grilamid L 25", "text_level": 1, "page_idx": 0},
        _tbl_item(
            "<table><thead><tr><th></th><th></th><th>Standard</th><th>Unit</th><th>Grilamid L 25</th></tr></thead>"
            "<tbody><tr><td>Melting point</td><td>DSC</td><td>ISO 11357</td><td>°C</td><td>178</td></tr></tbody></table>",
            page_idx=0,
        ),
        _tbl_item(
            "<table><tr><td>Density</td><td></td><td>ISO 1183</td><td>g/cm3</td><td>1.01</td></tr></table>",
            page_idx=0,
            caption=["General Properties"],
        ),
        # Cross-page running-header HEAD + continuation
        {"type": "text", "text": "Grilamid L 25", "text_level": 1, "page_idx": 1},
        _tbl_item(
            "<table><tr><td>Tensile Modulus</td><td>1 mm/min</td><td>ISO 527</td><td>MPa</td><td>1100</td></tr></table>",
            page_idx=1,
        ),
        # 2-col processing/storage table MUST NOT merge
        _tbl_item(
            "<table><tr><td>Storage</td><td>Store dry</td></tr>"
            "<tr><td>Handling precautions</td><td>Wear PPE</td></tr></table>",
            page_idx=2,
        ),
    ]
    paper_blocks = build_parsed_blocks("doc_m", "r1", payload, doc_type="PAPER")
    tds_blocks = build_parsed_blocks("doc_m", "r1", payload, doc_type="TDS")
    tds_tables = [b for b in tds_blocks if b.block_type == "table"]
    assert len(tds_tables) == 2
    main = tds_tables[0]
    storage = tds_tables[1]
    assert main.table_grid_json["num_rows"] == 4
    assert main.is_cross_page_merged is True
    assert main.page_span == [1, 2]
    # block_id & content_html of parent preserved!
    paper_t0 = next(b for b in paper_blocks if b.block_type == "table")
    assert main.block_id == paper_t0.block_id
    assert main.content_html == paper_t0.content_html
    assert storage.table_grid_json["non_property_table"] is True


def test_adhesive_mix_ratio_and_cure_scope_binding() -> None:
    payload = [
        _tbl_item(
            "<table>"
            "<tr><td colspan='4'>MIX RATIO</td></tr>"
            "<tr><td>MIX RATIO</td><td>Components</td><td>Parts by weight</td><td>Parts by volume</td></tr>"
            "<tr><td>MIX RATIO</td><td>Resin A</td><td>100</td><td>100</td></tr>"
            "<tr><td>MIX RATIO</td><td>Hardener B</td><td>23</td><td>30</td></tr>"
            "</table>",
            page_idx=0,
        ),
        _tbl_item(
            "<table>"
            "<tr><td colspan='4'>PROPERTIES OF THE CURED, NEAT FORMULATION</td></tr>"
            "<tr><td>GLASS TRANSITION</td><td>Cure:</td><td></td><td>$T_G$ [°C]</td></tr>"
            "<tr><td>GLASS TRANSITION</td><td>2 h 80 °C</td><td></td><td>95 - 105</td></tr>"
            "<tr><td>GLASS TRANSITION</td><td>15 min 120 °C + 2 h 160 °C</td><td></td><td>153 - 163</td></tr>"
            "<tr><td>FLEXURAL TEST</td><td>Cure:</td><td></td><td></td></tr>"
            "<tr><td>FLEXURAL TEST</td><td>2 h 120°C + 4 h 180°C</td><td></td><td></td></tr>"
            "<tr><td>FLEXURAL TEST</td><td>Flexural modulus</td><td>[MPa]</td><td>2800</td></tr>"
            "</table>",
            page_idx=1,
        ),
    ]
    blocks = build_parsed_blocks("doc_adh", "r1", payload, doc_type="TDS")
    t1 = [b for b in blocks if b.block_type == "table"][1]
    assert t1.table_grid_json["has_valid_header"] is True
    ctxs = {r["row_idx"]: r for r in t1.table_grid_json["row_condition_contexts"]}
    assert ctxs[2]["mix_ratio_by_weight"] == "100:23"
    assert ctxs[2]["cure_schedule"] == "2 h 80 °C"
    assert ctxs[3]["cure_schedule"] == "15 min 120 °C + 2 h 160 °C"
    assert ctxs[6]["cure_schedule"] == "2 h 120°C + 4 h 180°C"


def test_plaintext_kv_extraction_preserves_original_text_blocks() -> None:
    payload = [
        {"type": "text", "text": "Cure: 16 hours / 104°F (40°C)", "page_idx": 2},
        {"type": "text", "text": "Flexural Strength", "page_idx": 2},
        {"type": "text", "text": "8,847 psi (61 Mpa)", "page_idx": 2},
        {"type": "text", "text": "Tensile strength (ISO R527) at 73°F (23°C)", "page_idx": 3},
        {"type": "text", "text": "3,773 psi (26 Mpa)", "page_idx": 3},
    ]
    blocks = build_parsed_blocks("doc_kv", "r1", payload, doc_type="TDS")
    before_ids = [b.block_id for b in blocks]
    kv_tables = extract_tds_plaintext_kv_tables(blocks, doc_id="doc_kv", doc_type="TDS")
    assert [b.block_id for b in blocks] == before_ids
    assert len(kv_tables) == 1
    rows = kv_tables[0]["rows"]
    assert len(rows) == 2
    assert rows[0]["property"] == "Flexural Strength"
    assert rows[0]["value"] == "61"
    assert rows[0]["unit"] == "Mpa"
    assert rows[0]["cure_schedule"] == "16 hours / 104°F (40°C)"
    assert rows[1]["standard"] == "ISO R527"
    assert rows[1]["value"] == "26"


# ---------------------------------------------------------------------------
# Real cached flagship TDS end-to-end regression tests (skip if cache absent)
# ---------------------------------------------------------------------------


def test_real_cache_celanese_fortron_1140l4() -> None:
    sha, cl = _load_cached_content_list("celanese_fortron_1140l4")
    paper = build_parsed_blocks(sha, "t", cl, doc_type="PAPER")
    tds = build_parsed_blocks(sha, "t", cl, doc_type="TDS")
    p_tabs = [b for b in paper if b.block_type == "table"]
    t_tabs = [b for b in tds if b.block_type == "table"]
    assert sum(1 for t in p_tabs if t.table_grid_json["has_valid_header"]) == 0
    assert sum(1 for t in t_tabs if t.table_grid_json["has_valid_header"]) == 5
    assert t_tabs[4].table_grid_json["non_property_table"] is True
    assert [b.block_id for b in paper] == [b.block_id for b in tds]


def test_real_cache_victrex_peek_450g() -> None:
    sha, cl = _load_cached_content_list("victrex_peek_450g")
    tds = build_parsed_blocks(sha, "t", cl, doc_type="TDS")
    tabs = [b for b in tds if b.block_type == "table"]
    assert tabs[0].table_grid_json["has_valid_header"] is True
    assert tabs[0].table_grid_json["header_inferred_by"] == "colspan_banner_strip"
    assert len(tabs[0].table_grid_json["section_banners"]) == 5
    assert len(tabs[0].table_grid_json["qualitative_no_break"]) == 2
    assert tabs[1].table_grid_json["mineru_empty_table"] is True
    assert tabs[2].table_grid_json["header_inferred_by"] == "campus_schema"
    assert tabs[3].table_grid_json["non_property_table"] is True


@pytest.mark.parametrize(
    ("name", "expected_min_hdr", "expect_dual", "expect_nb"),
    [
        ("crastin_s600f20", 1, False, True),
        ("delrin_500p_nc010", 2, False, False),
        ("dupont_zytel_fr50_pa66", 3, True, False),
    ],
)
def test_real_cache_campus_flagships(
    name: str,
    expected_min_hdr: int,
    expect_dual: bool,
    expect_nb: bool,
) -> None:
    sha, cl = _load_cached_content_list(name)
    paper = build_parsed_blocks(sha, "t", cl, doc_type="PAPER")
    tds = build_parsed_blocks(sha, "t", cl, doc_type="TDS")
    id_before = {b.source_key: b.block_id for b in paper}
    assert all(id_before[b.source_key] == b.block_id for b in tds if b.source_key in id_before)
    tabs = [b for b in tds if b.block_type == "table"]
    assert sum(1 for t in tabs if t.table_grid_json["has_valid_header"]) >= expected_min_hdr
    assert any(t.is_cross_page_merged for t in tabs)
    if expect_dual:
        assert any(t.table_grid_json.get("dual_state_slash_values") for t in tabs)
    if expect_nb:
        assert any(t.table_grid_json.get("qualitative_no_break") for t in tabs)


def test_real_cache_grilamid_l25_merges_and_flags_concat() -> None:
    sha, cl = _load_cached_content_list("ems_grilamid_l25_pa12")
    tds = build_parsed_blocks(sha, "t", cl, doc_type="TDS")
    tabs = [b for b in tds if b.block_type == "table"]
    assert tabs[0].table_grid_json["num_rows"] == 25
    assert tabs[0].merge_audit_json["same_page_merged"] is True
    assert len(tabs[0].table_grid_json["suspected_concatenated_values"]) >= 5
    # 2-col processing tables stay blacklisted and unmerged
    assert sum(1 for t in tabs if t.table_grid_json.get("non_property_table")) == 3


def test_real_cache_araldite_2014_no_storage_false_merge_and_kv() -> None:
    sha, cl = _load_cached_content_list("huntsman_araldite_2014_1")
    tds = build_parsed_blocks(sha, "t", cl, doc_type="TDS", enable_headerless_table_merge=True)
    tabs = [b for b in tds if b.block_type == "table"]
    assert tabs[-1].table_grid_json["non_property_table"] is True
    assert tabs[-1].table_grid_json["blacklist_reason"] in {"storage", "handling"}
    assert not any(t.is_cross_page_merged for t in tabs)
    kv = extract_tds_plaintext_kv_tables(tds, doc_id=sha, doc_type="TDS")
    assert len(kv) == 1
    props = {r["property"] for r in kv[0]["rows"]}
    assert "Flexural Strength" in props
    assert "Tensile strength" in props
    assert "Elongation at break" in props


@pytest.mark.parametrize(
    "name",
    ["huntsman_araldite_ly556_aradur22962", "huntsman_araldite_ly556_xb3473"],
)
def test_real_cache_ly556_adhesive_mix_and_cure(name: str) -> None:
    sha, cl = _load_cached_content_list(name)
    tds = build_parsed_blocks(sha, "t", cl, doc_type="TDS")
    tabs = [b for b in tds if b.block_type == "table"]
    adh_tabs = [t for t in tabs if (t.merge_audit_json or {}).get("adhesive_context")]
    assert adh_tabs
    best = max(adh_tabs, key=lambda t: t.merge_audit_json["adhesive_context"]["bound_rows"])
    ctx = best.merge_audit_json["adhesive_context"]
    assert ctx["mix_ratio"]["mix_ratio_by_weight"] == "100:23"
    assert ctx["bound_rows"] >= 20
    assert any(t.table_grid_json.get("blacklist_reason") == "personal_hygiene" for t in tabs)


def test_real_cache_vespel_and_grivory() -> None:
    sha_v, cl_v = _load_cached_content_list("dupont_vespel_sp1_pi")
    tds_v = build_parsed_blocks(sha_v, "t", cl_v, doc_type="TDS")
    tabs_v = [b for b in tds_v if b.block_type == "table"]
    assert len(tabs_v[0].table_grid_json["suspected_concatenated_values"]) >= 10
    assert tabs_v[1].table_grid_json["mineru_empty_table"] is True

    sha_g, cl_g = _load_cached_content_list("ems_grivory_ht2v5h_ppa")
    tds_g = build_parsed_blocks(sha_g, "t", cl_g, doc_type="TDS")
    tabs_g = [b for b in tds_g if b.block_type == "table"]
    assert tabs_g[0].table_grid_json["num_rows"] == 26
    assert len(tabs_g[0].table_grid_json["dual_state_slash_values"]) >= 8


# ---------------------------------------------------------------------------
# Review fix regressions ([M1], [M7], [M8])
# ---------------------------------------------------------------------------


def test_m1_include_image_blocks_still_isolates_blacklisted_tds_tables() -> None:
    payload = [
        {"type": "image", "page_idx": 0, "img_path": "images/fig1.png", "image_caption": ["Fig 1"]},
        _tbl_item(
            "<table><thead><tr><th>Property</th><th>Value</th><th>Unit</th></tr></thead>"
            "<tbody><tr><td>Density</td><td>1.20</td><td>g/cm3</td></tr></tbody></table>",
            page_idx=0,
        ),
        _tbl_item(
            "<table><tr><td>Storage</td><td>Keep dry in sealed bags</td><td>Note</td></tr>"
            "<tr><td>Handling precautions</td><td>Wear gloves</td><td>PPE</td></tr></table>",
            page_idx=1,
        ),
    ]
    blocks = build_parsed_blocks(
        "doc_m1",
        "r1",
        payload,
        doc_type="TDS",
        include_image_blocks=True,
        enable_headerless_table_merge=True,
    )
    tables = [b for b in blocks if b.block_type == "table"]
    assert len(tables) == 2
    assert tables[0].table_grid_json["num_rows"] == 2
    assert tables[1].table_grid_json["non_property_table"] is True
    assert not any(t.is_cross_page_merged for t in tables)


def test_m7_campus_child_banner_rows_promoted_not_appended_as_data() -> None:
    payload = [
        {"type": "text", "text": "Delrin® 500P NC010", "text_level": 1, "page_idx": 0},
        _tbl_item(
            "<table>"
            "<tr><td colspan='3'>Product information</td></tr>"
            "<tr><td>Resin Identification</td><td>POM</td><td>ISO 1043</td></tr>"
            "</table>",
            page_idx=0,
        ),
        {"type": "text", "text": "Delrin® 500P NC010", "text_level": 1, "page_idx": 1},
        _tbl_item(
            "<table>"
            "<tr><td colspan='3'>Electrical properties</td></tr>"
            "<tr><td>Relative permittivity</td><td>3.8</td><td>IEC 62631-2-1</td></tr>"
            "<tr><td>Volume resistivity</td><td>&gt;1E13/2.7E10</td><td>IEC 62631-3-1</td></tr>"
            "</table>",
            page_idx=1,
        ),
    ]
    blocks = build_parsed_blocks("doc_m7", "r1", payload, doc_type="TDS")
    tables = [b for b in blocks if b.block_type == "table"]
    assert len(tables) == 1
    grid = tables[0].table_grid_json
    row_texts = [r[0]["text"] for r in grid["cells"]]
    # Banner row from child table must NOT appear as a data row
    assert "Electrical properties" not in row_texts
    assert len(grid["cells"]) == 4
    assert any(s["section"] == "Electrical properties" for s in grid["section_banners"])
    assert grid["cells"][2][1]["row_section_context"] == "Electrical properties"
    # Dual-state row index must align with the ACTUAL row (3, not shifted by dropped banner)
    dual = grid["dual_state_slash_values"]
    assert len(dual) == 1
    assert dual[0]["row_idx"] == 3
    assert "Volume resistivity" in grid["cells"][dual[0]["row_idx"]][0]["text"]


def test_m8_adhesive_scope_does_not_pollute_water_absorption_or_density() -> None:
    payload = [
        _tbl_item(
            "<table>"
            "<tr><td colspan='4'>MIX RATIO</td></tr>"
            "<tr><td>MIX RATIO</td><td>Components</td><td>Parts by weight</td><td>Parts by volume</td></tr>"
            "<tr><td>MIX RATIO</td><td>Resin A</td><td>100</td><td>100</td></tr>"
            "<tr><td>MIX RATIO</td><td>Hardener B</td><td>23</td><td>30</td></tr>"
            "</table>",
            page_idx=0,
        ),
        _tbl_item(
            "<table>"
            "<thead><tr><th>Property</th><th>Condition</th><th>Value</th></tr></thead>"
            "<tbody>"
            "<tr><td>Water absorption</td><td>24 h at 23 °C</td><td>0.5%</td></tr>"
            "<tr><td>Density</td><td>23 °C</td><td>1.15 g/cm3</td></tr>"
            "</tbody></table>",
            page_idx=0,
        ),
        _tbl_item(
            "<table>"
            "<thead><tr><th>Property</th><th>Condition</th><th>Value</th></tr></thead>"
            "<tbody>"
            "<tr><td>Cure:</td><td></td><td></td></tr>"
            "<tr><td>Tg</td><td>2 h 80 °C</td><td>100 °C</td></tr>"
            "<tr><td>Density</td><td>23 °C</td><td>1.18 g/cm3</td></tr>"
            "</tbody></table>",
            page_idx=1,
        ),
    ]
    blocks = build_parsed_blocks("doc_m8", "r1", payload, doc_type="TDS")
    tables = [b for b in blocks if b.block_type == "table"]
    water_tbl = tables[1]
    cure_tbl = tables[2]
    assert "row_condition_contexts" not in water_tbl.table_grid_json
    assert not any(
        "row_condition_context" in cell
        for row in water_tbl.table_grid_json["cells"]
        for cell in row
    )
    # Header row must never be stamped with row_condition_context
    assert "row_condition_context" not in cure_tbl.table_grid_json["cells"][0][0]
    ctxs = {r["row_idx"]: r for r in cure_tbl.table_grid_json["row_condition_contexts"]}
    # Tg row gets its own cure schedule, but look-ahead must NOT leak it to Density!
    assert ctxs[2]["cure_schedule"] == "2 h 80 °C"
    assert 3 not in ctxs
