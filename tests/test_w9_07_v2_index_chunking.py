"""W9-07 tests: V2 chunking, dual-column BM25, is_noise pre-filter, aliases, dedup."""

from __future__ import annotations

import contextlib
import json
import math
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from pymilvus import MilvusClient

from polymer_kb.config import get_settings
from polymer_kb.domain.properties import PROPERTY_VOCABULARY
from polymer_kb.query.retriever import _dedup_child_chunks_by_block_id
from polymer_kb.sync.filter_builder import MilvusFilterBuilder, RetrievalFilter
from polymer_kb.sync.milvus_store import (
    CHANNEL_BM25,
    CHANNEL_EXACT,
    DENSE_DIM,
    MilvusIndexStore,
    SearchHit,
)
from polymer_kb.sync.property_card import (
    FIELD_BYTE_LIMITS,
    PROPERTY_ZH_LABELS,
    ChunkDocument,
    _bbox_json,
    build_contextual_header,
    build_v2_parsed_chunks,
    build_v2_property_card_chunks,
    detect_chunk_lang,
    is_ingest_noise_block,
    prepare_chunk_document,
)

_TEMP_V2_COLLECTION = "w907_test_v2_chunks"
_TEMP_V2_COLLECTION_ALT = "w907_test_v2_chunks_alt"
_TEMP_V2_ALIAS = "w907_test_v2_alias"
_FROZEN_COLLECTION = "polymer_knowledge_chunks"


def _unit_vec(seed: int = 0) -> list[float]:
    vec = [0.0] * DENSE_DIM
    vec[seed % DENSE_DIM] = 1.0
    vec[(seed + 3) % DENSE_DIM] = 0.2
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec]


def _prop_row(
    prop_id: str,
    name: str,
    category: str,
    val: str,
    unit: str | None,
    *,
    si_lower: float | None = None,
    si_upper: float | None = None,
    si_unit: str | None = None,
    value_relation: str = "exact",
    enum_value_std: str | None = None,
    condition_state: str | None = None,
    condition_temp_c: float | None = None,
    test_standard_raw: str | None = None,
) -> dict[str, Any]:
    return {
        "prop_id": prop_id,
        "property_category": category,
        "property_name_std": name,
        "value_role": "typical",
        "raw_value_str": val,
        "raw_unit": unit,
        "value_relation": value_relation,
        "si_lower": si_lower,
        "si_upper": si_upper,
        "si_unit": si_unit,
        "enum_value_std": enum_value_std,
        "test_standard_raw": test_standard_raw,
        "test_standard_family": None,
        "specimen_code": None,
        "condition_state": condition_state,
        "condition_temp_c": condition_temp_c,
        "condition_humidity_pct": None,
        "condition_load_mpa": None,
        "condition_thickness_mm": None,
        "condition_frequency_hz": None,
        "evidence_page": 2,
        "trust_level": "expert_verified",
        "review_status": "approved",
        "conflict_group_id": None,
        "is_latest_revision": True,
    }


def _make_search_hit(chunk_id: str, block_id: str, score: float) -> SearchHit:
    return SearchHit(
        chunk_id=chunk_id,
        score=score,
        chunk_kind="parsed_chunk",
        block_type="text",
        doc_id="doc_1",
        block_id=block_id,
        doc_type="PAPER",
        polymer_family="PA66",
        canonical_grade="",
        page_no=1,
        bbox_json="[]",
        trust_level="raw_fact",
        is_searchable=True,
        scope_tag="public",
        header_context="h",
        body_text=f"body {chunk_id}",
        footnote_text="",
        searchable_text=f"body {chunk_id}",
        exact_tokens="",
        channels=(CHANNEL_BM25,),
    )


def test_bbox_json_never_corrupts_json() -> None:
    huge_boxes = [{"page": i, "x0": 12.345, "y0": 67.89, "x1": 234.56, "y1": 345.67} for i in range(120)]
    serialized = _bbox_json(huge_boxes)
    assert len(serialized.encode("utf-8")) <= FIELD_BYTE_LIMITS["bbox_json"]
    parsed = json.loads(serialized)
    assert isinstance(parsed, list)
    assert 0 < len(parsed) < len(huge_boxes)

    # Single oversized box falls back safely to "[]".
    giant_single = [{"payload": "x" * 3000}]
    assert _bbox_json(giant_single) == "[]"
    assert json.loads(_bbox_json(giant_single)) == []

    # Already-corrupted JSON string falls back safely to "[]".
    assert _bbox_json('[{"x0": 1, "y0": 2') == "[]"

    # prepare_chunk_document enforces valid bbox_json instead of byte-slicing.
    bad_chunk = ChunkDocument(
        chunk_id="w907-bad-bbox",
        chunk_kind="parsed_chunk",
        block_type="text",
        doc_id="doc_1",
        block_id="w907-bad-bbox",
        doc_type="PAPER",
        polymer_family="PA66",
        canonical_grade="",
        page_no=1,
        bbox_json=json.dumps(huge_boxes),
        trust_level="raw_fact",
        is_searchable=True,
        scope_tag="public",
        header_context="",
        body_text="text",
        footnote_text="",
        searchable_text="text",
        exact_tokens="",
    )
    prepared = prepare_chunk_document(bad_chunk)
    assert len(prepared.bbox_json.encode("utf-8")) <= FIELD_BYTE_LIMITS["bbox_json"]
    assert isinstance(json.loads(prepared.bbox_json), list)


def test_contextual_header_skips_empty_and_multi() -> None:
    hdr = build_contextual_header(
        {"doc_id": "d1", "file_name": "001_Polymers_PA66_Study.pdf", "polymer_family": "PA66", "doc_type": "PAPER"},
        "3. Results > 3.1 Tensile",
    )
    assert hdr == "[Doc: 001_Polymers_PA66_Study | Family: PA66 | Type: PAPER | Sec: 3. Results > 3.1 Tensile]"

    hdr_multi = build_contextual_header(
        {"doc_id": "d2", "polymer_family": "MULTI", "doc_type": "PAPER"},
        "",
    )
    assert "Family:" not in hdr_multi
    assert "Sec:" not in hdr_multi
    assert "Doc: d2" in hdr_multi


def test_detect_chunk_lang_and_ingest_noise() -> None:
    assert detect_chunk_lang("聚酰胺66的拉伸强度与阻燃机理研究") == "zh"
    assert detect_chunk_lang("Recycled aramid fiber reinforced polyamide composite") == "en"
    assert detect_chunk_lang("PA66 拉伸强度 tensile strength 185 MPa ISO 527") == "mixed"

    # Never flag TDS, table, formula, or card.
    assert not is_ingest_noise_block("References", "References", block_type="text", doc_type="TDS")
    assert not is_ingest_noise_block("[1] Smith et al. DOI: 10.1/x", "References", block_type="table", doc_type="PAPER")
    assert not is_ingest_noise_block("x=1", "References", block_type="formula", doc_type="PAPER")
    assert not is_ingest_noise_block("card", "References", block_type="card", doc_type="PAPER")

    # Flag references, headings, front matter, author bylines, and MDPI boilerplate.
    assert is_ingest_noise_block("[1] Smith J., et al. Polymers 2024.", "5. References", block_type="text", doc_type="PAPER")
    assert is_ingest_noise_block("3.1 Mechanical Properties", "3. Results", block_type="heading", doc_type="PAPER")
    assert is_ingest_noise_block("DOI: 10.3969/j.issn.1001-9278.2026.01.001", "", block_type="text", doc_type="PAPER")
    assert is_ingest_noise_block("Author Contributions: Conceptualization, A.B. and C.D.; writing.", "Author Contributions", block_type="text", doc_type="PAPER")
    assert is_ingest_noise_block("Copyright: © 2026 by the authors. Licensee MDPI, Basel.", "", block_type="text", doc_type="PAPER")

    # Keep substantive scientific prose.
    assert not is_ingest_noise_block(
        "The recycled aramid fiber significantly improved tensile strength of PA6 composites through enhanced interfacial adhesion.",
        "3.2 Mechanical Properties",
        block_type="text",
        doc_type="PAPER",
    )


def test_v2_parent_child_long_text_splitting() -> None:
    para = (
        "Recycled aramid fiber reinforced polyamide 6 composite exhibits improved interfacial shear strength "
        "after plasma surface treatment. "
    )
    long_body = "\n\n".join(f"Paragraph {i}: {para * 4}" for i in range(10))
    block_id = "doc_long_" + "a" * 95
    doc_row = {"doc_id": "doc_long", "doc_type": "PAPER", "polymer_family": "PA6", "file_name": "Aramid_PA6.pdf"}
    block_row = {
        "block_id": block_id,
        "doc_id": "doc_long",
        "page_no": 4,
        "block_type": "text",
        "section_path": "3. Results",
        "content_text": long_body,
        "bbox": [{"x0": 1, "y0": 2, "x1": 3, "y1": 4}],
    }
    chunks = build_v2_parsed_chunks(block_row, doc_row, max_text_chars=1600, overlap_chars=240)
    assert len(chunks) >= 3
    for idx, ch in enumerate(chunks):
        assert ch.chunk_id.endswith(f"#c{idx}")
        assert len(ch.chunk_id.encode("utf-8")) <= 110
        assert ch.block_id == block_id
        assert ch.parent_block_id == block_id
        assert "[Doc: Aramid_PA6" in ch.header_context
        assert ch.is_noise is False
        assert ch.searchable_text_zh
        assert ch.searchable_text_en
        json.loads(ch.bbox_json)
    # Verify non-empty overlap between consecutive slices.
    assert any(
        tok in chunks[1].body_text
        for tok in chunks[0].body_text[-240:].split()
        if len(tok) > 5
    )


def test_v2_parent_child_tall_table_replays_header_caption_footnote() -> None:
    header = [
        [{"text": "Sample"}, {"text": "Tensile (MPa)"}, {"text": "Impact (kJ/m2)"}],
        [{"text": "ID"}, {"text": "ISO 527"}, {"text": "ISO 179"}],
    ]
    data = [
        [{"text": f"PA6-S{i}"}, {"text": f"{80 + i}"}, {"text": f"{5 + i * 0.2:.1f}", "footnote_markers": ["*"] if i < 10 else []}]
        for i in range(25)
    ]
    grid = {
        "caption": "Table 2. Mechanical properties of PA6 composites",
        "header_row_count": 2,
        "cells": header + data,
    }
    block_row = {
        "block_id": "doc_tbl_p5_table_1",
        "doc_id": "doc_tbl",
        "page_no": 5,
        "block_type": "table",
        "section_path": "3.1 Mechanical Properties",
        "content_text": "fallback",
        "table_grid_json": grid,
        "linked_footnote_text": "* Tested dry at 23C according to ISO 527.\n† Annealed at 120C.",
        "bbox": [],
    }
    doc_row = {"doc_id": "doc_tbl", "doc_type": "PAPER", "polymer_family": "PA6", "file_name": "PA6_Table.pdf"}
    chunks = build_v2_parsed_chunks(block_row, doc_row, max_table_rows=10)
    assert len(chunks) == 3
    for idx, ch in enumerate(chunks):
        assert ch.chunk_id == f"doc_tbl_p5_table_1#t{idx}"
        assert ch.block_id == "doc_tbl_p5_table_1"
        assert ch.parent_block_id == "doc_tbl_p5_table_1"
        assert ch.block_type == "table"
        assert ch.is_noise is False
        assert "Table 2. Mechanical properties of PA6 composites" in ch.body_text
        assert "Sample | Tensile (MPa) | Impact (kJ/m2)" in ch.body_text
        assert "ID | ISO 527 | ISO 179" in ch.body_text
        assert "Tested dry at 23C" in ch.footnote_text


def test_v2_property_cards_zero_na_bilingual_and_category_split() -> None:
    assert set(PROPERTY_ZH_LABELS.keys()) == set(PROPERTY_VOCABULARY.keys())
    rows = [
        _prop_row("p1", "density", "Physical", "1.38", "g/cm3", si_lower=1.38, si_upper=1.38, si_unit="g/cm3"),
        _prop_row("p2", "water_absorption_24h", "Physical", "1.2", "%", si_lower=1.2, si_upper=1.2, si_unit="%"),
        _prop_row("p3", "tensile_strength", "Mechanical", "185", "MPa", si_lower=185, si_upper=185, si_unit="MPa", condition_state="dry", condition_temp_c=23.0, test_standard_raw="ISO 527-2"),
        _prop_row("p4", "glass_transition_temp", "Thermal", "65", "°C", si_lower=65, si_upper=65, si_unit="degC"),
        _prop_row("p5", "volume_resistivity", "Electrical", "1e15", "Ohm*cm", si_lower=1e15, si_upper=1e15, si_unit="Ohm*cm"),
        _prop_row("p6", "ul94_rating", "Flame", "V-0", None, value_relation="enum", enum_value_std="V-0"),
    ]
    cards = build_v2_property_card_chunks(
        rows,
        grade_id="grade_zytel",
        canonical_grade="Zytel 70G33L",
        doc_id="doc_tds1",
        polymer_family="PA66",
        doc_type="TDS",
        manufacturer="DuPont",
        scope_tag="public",
    )
    assert len(cards) == 5
    all_text = "\n".join(c.body_text for c in cards)
    assert "N/A" not in all_text
    assert "拉伸强度" in all_text
    assert "UL94阻燃等级" in all_text
    assert "体积电阻率" in all_text
    assert "24h吸水率" in all_text
    assert "玻璃化转变温度(Tg)" in all_text
    ids = {c.chunk_id for c in cards}
    assert any(cid.endswith("#cat_flame") for cid in ids)
    assert any(cid.endswith("#cat_electrical") for cid in ids)
    assert any(cid.endswith("#cat_physical") for cid in ids)
    for c in cards:
        assert c.chunk_lang == "mixed"
        assert c.is_noise is False
        assert "70G33L" in c.exact_tokens
        assert c.searchable_text_zh
        assert c.searchable_text_en


def test_filter_builder_exclude_noise_backward_compatible() -> None:
    expr_default = RetrievalFilter().to_milvus_expr()
    assert "is_noise" not in expr_default
    expr_excl = RetrievalFilter(exclude_noise=True).to_milvus_expr()
    assert "is_noise == false" in expr_excl
    assert MilvusFilterBuilder().eq("is_noise", False).build() == "is_noise == false"


def test_dedup_child_chunks_by_block_id_keeps_best_slice() -> None:
    ranked = [
        (_make_search_hit("b1#c1", "b1", 0.92), 0.92),
        (_make_search_hit("b1#c0", "b1", 0.85), 0.85),
        (_make_search_hit("card_1", "", 0.80), 0.80),
        (_make_search_hit("card_2", "", 0.78), 0.78),
        (_make_search_hit("b2#t0", "b2", 0.75), 0.75),
    ]
    deduped = _dedup_child_chunks_by_block_id(ranked)
    assert [h.chunk_id for h, _s in deduped] == ["b1#c1", "card_1", "card_2", "b2#t0"]


@pytest.fixture
def live_v2_store() -> Iterator[MilvusIndexStore]:
    settings = get_settings()
    raw = MilvusClient(uri=settings.milvus_uri, timeout=15)
    for alias in (_TEMP_V2_ALIAS,):
        with contextlib.suppress(Exception):
            raw.drop_alias(alias)
    for name in (_TEMP_V2_COLLECTION, _TEMP_V2_COLLECTION_ALT):
        if raw.has_collection(name):
            raw.drop_collection(name)
    raw.close()

    store = MilvusIndexStore(
        settings.milvus_uri,
        collection_name=_TEMP_V2_COLLECTION,
        schema_version="v2",
        timeout=30,
    )
    try:
        store.ensure_ready()
        yield store
    finally:
        store.close()
        cleanup = MilvusClient(uri=settings.milvus_uri, timeout=15)
        try:
            with contextlib.suppress(Exception):
                cleanup.drop_alias(_TEMP_V2_ALIAS)
            for name in (_TEMP_V2_COLLECTION, _TEMP_V2_COLLECTION_ALT):
                if cleanup.has_collection(name):
                    cleanup.drop_collection(name)
        finally:
            cleanup.close()


def test_live_milvus_v2_dual_bm25_noise_filter_and_alias(live_v2_store: MilvusIndexStore) -> None:
    assert live_v2_store.is_v2_schema is True

    c_en_clean = ChunkDocument(
        chunk_id="w907_en_1",
        chunk_kind="parsed_chunk",
        block_type="text",
        doc_id="w907_d1",
        block_id="w907_en_1",
        doc_type="PAPER",
        polymer_family="PA66",
        canonical_grade="",
        page_no=1,
        bbox_json="[]",
        trust_level="raw_fact",
        is_searchable=True,
        scope_tag="public",
        header_context="[Doc: Aramid | Family: PA66 | Type: PAPER]",
        body_text="The recycled aramid fibers reinforced polyamide 66 Zytel 70G33L matrix.",
        footnote_text="",
        searchable_text="The recycled aramid fibers reinforced polyamide 66 Zytel 70G33L matrix.",
        exact_tokens="70G33L PA66",
        dense_vector=_unit_vec(1),
        searchable_text_zh="The recycled aramid fibers reinforced polyamide 66 Zytel 70G33L matrix.",
        searchable_text_en="The recycled aramid fibers reinforced polyamide 66 Zytel 70G33L matrix.",
        chunk_lang="en",
        is_noise=False,
        parent_block_id="w907_en_1",
    )
    c_zh_clean = replace(
        c_en_clean,
        chunk_id="w907_zh_1",
        block_id="w907_zh_1",
        parent_block_id="w907_zh_1",
        body_text="回收芳纶纤维增强聚酰胺复合材料界面粘结阻燃机理研究",
        searchable_text="回收芳纶纤维增强聚酰胺复合材料界面粘结阻燃机理研究",
        searchable_text_zh="回收芳纶纤维增强聚酰胺复合材料界面粘结阻燃机理研究",
        searchable_text_en="",
        exact_tokens="PA6",
        chunk_lang="zh",
        is_noise=False,
        dense_vector=_unit_vec(2),
    )
    c_noise = replace(
        c_en_clean,
        chunk_id="w907_noise_1",
        block_id="w907_noise_1",
        parent_block_id="w907_noise_1",
        body_text="References: recycled aramid fibers Zytel 70G33L 阻燃机理",
        searchable_text="References: recycled aramid fibers Zytel 70G33L 阻燃机理",
        searchable_text_zh="References: recycled aramid fibers Zytel 70G33L 阻燃机理",
        searchable_text_en="References recycled aramid fibers Zytel 70G33L",
        exact_tokens="70G33L",
        chunk_lang="mixed",
        is_noise=True,
        dense_vector=_unit_vec(3),
    )
    live_v2_store.upsert_chunks([c_en_clean, c_zh_clean, c_noise])
    live_v2_store.flush()

    # 1. English stemming ("recycling" matches "recycled") + is_noise pre-filter!
    res_en = live_v2_store.channel_search(
        "recycling aramid",
        use_dense=False,
        use_bm25=True,
        use_exact=False,
        exclude_noise=True,
    )
    en_ids = [h.chunk_id for h in res_en[CHANNEL_BM25]]
    assert "w907_en_1" in en_ids
    assert "w907_noise_1" not in en_ids

    # 2. Chinese BM25 + is_noise pre-filter!
    res_zh = live_v2_store.channel_search(
        "阻燃机理",
        use_dense=False,
        use_bm25=True,
        use_exact=False,
        exclude_noise=True,
    )
    zh_ids = [h.chunk_id for h in res_zh[CHANNEL_BM25]]
    assert "w907_zh_1" in zh_ids
    assert "w907_noise_1" not in zh_ids

    # 3. Exact TEXT_MATCH channel + is_noise pre-filter!
    res_ex = live_v2_store.channel_search(
        "70G33L",
        use_dense=False,
        use_bm25=False,
        use_exact=True,
        exclude_noise=True,
    )
    ex_ids = [h.chunk_id for h in res_ex[CHANNEL_EXACT]]
    assert ex_ids == ["w907_en_1"]

    # 4. Alias blue/green bind + auto-detect V2 schema when opened via alias (default schema_version="v1")!
    live_v2_store.bind_alias(_TEMP_V2_ALIAS, _TEMP_V2_COLLECTION)
    assert _TEMP_V2_ALIAS in live_v2_store.list_aliases(_TEMP_V2_COLLECTION)
    info = live_v2_store.describe_alias(_TEMP_V2_ALIAS)
    assert info is not None and info["collection_name"] == _TEMP_V2_COLLECTION

    settings = get_settings()
    alias_store = MilvusIndexStore(settings.milvus_uri, collection_name=_TEMP_V2_ALIAS)
    try:
        alias_store.ensure_ready()
        assert alias_store.is_v2_schema is True
        res_alias = alias_store.channel_search(
            "recycling",
            use_dense=False,
            use_bm25=True,
            use_exact=False,
            exclude_noise=True,
        )
        assert [h.chunk_id for h in res_alias[CHANNEL_BM25]] == ["w907_en_1"]
    finally:
        alias_store.close()

    # 5. Blue/green alter_alias repoints atomically to alt collection.
    alt_store = MilvusIndexStore(
        settings.milvus_uri,
        collection_name=_TEMP_V2_COLLECTION_ALT,
        schema_version="v2",
        timeout=30,
    )
    try:
        alt_store.ensure_ready()
        live_v2_store.bind_alias(_TEMP_V2_ALIAS, _TEMP_V2_COLLECTION_ALT)
        info2 = live_v2_store.describe_alias(_TEMP_V2_ALIAS)
        assert info2 is not None and info2["collection_name"] == _TEMP_V2_COLLECTION_ALT
    finally:
        alt_store.close()

    live_v2_store.drop_alias(_TEMP_V2_ALIAS)
    assert live_v2_store.describe_alias(_TEMP_V2_ALIAS) is None


def test_frozen_v1_collection_untouched() -> None:
    settings = get_settings()
    client = MilvusClient(uri=settings.milvus_uri, timeout=15)
    try:
        stats = client.get_collection_stats(_FROZEN_COLLECTION)
        assert int(stats["row_count"]) == 1077
    finally:
        client.close()


# ---------------------------------------------------------------------------
# W9-07 Adversarial Review Regression Tests (P1 / P2 fixes)
# ---------------------------------------------------------------------------


def test_p1_1_ingest_noise_avoids_all_6_false_positives() -> None:
    # 1. Substantive sentence under Abbreviations header (live FP doc_d363c9a5c2c3_p2_text_437523a75412)
    assert not is_ingest_noise_block(
        "The reaction equation of the synthesis of the investigated poly(tetramethylene itaconate) (PBItc) is shown in Fig. 3.",
        "Eco conscious synthesis > Abbreviations",
        block_type="text",
        doc_type="PAPER",
    )
    # 2. En boiler prefix with substantive verb
    assert not is_ingest_noise_block(
        "Supplementary materials were characterized by FTIR and TGA.",
        "3. Results",
        block_type="text",
        doc_type="PAPER",
    )
    assert not is_ingest_noise_block(
        "Funding of the new reactor enabled continuous melt compounding at 260 C.",
        "2. Methods",
        block_type="text",
        doc_type="PAPER",
    )
    # 3. Caption with numeric/property metrics
    assert not is_ingest_noise_block(
        "Figure 4. LOI values of EP/APP (28.5%) and UL-94 V-0 ratings.",
        "3.3 Flame Retardancy",
        block_type="text",
        doc_type="PAPER",
    )
    # 4. Sample/Control list not mistaken for author byline
    assert not is_ingest_noise_block(
        "Sample A, Sample B and Control C*",
        "2.1 Formulations",
        block_type="text",
        doc_type="PAPER",
    )
    # 5. Non-reference section containing the word "References"
    assert not is_ingest_noise_block(
        "All standards were applied per ISO 527 and ASTM D638 testing guidelines.",
        "2.2 Standard References and Methods",
        block_type="text",
        doc_type="PAPER",
    )
    # 6. LAB_EXPERIMENT / PROJECT_REPORT heading/body with numeric findings
    assert not is_ingest_noise_block(
        "1. 实验结果：PA66/GF30 拉伸强度达 185 MPa",
        "1. 实验结果：PA66/GF30 拉伸强度达 185 MPa",
        block_type="heading",
        doc_type="LAB_EXPERIMENT",
    )


def test_p1_2_contextual_header_keeps_trailing_leaves() -> None:
    long_title = "Very Long Paper Title About Conductive Hydrogels and Polymer Nanocomposites for Biomedical Sensors"
    section_path = (
        f"{long_title} > 2. Experimental Section and Materials Preparation Protocol > "
        "2.7. Nanogels Injectability Test"
    )
    hdr = build_contextual_header(
        {"doc_id": "d_hdr", "file_name": f"{long_title}.pdf", "polymer_family": "MULTI", "doc_type": "PAPER"},
        section_path,
    )
    assert "2.7. Nanogels Injectability Test" in hdr
    assert hdr.count(long_title[:40]) == 1  # duplicate title segment stripped


def test_p1_3_bbox_json_handles_non_serializable_and_nan() -> None:
    assert _bbox_json([object()]) == "[]"
    assert _bbox_json([{"x0": float("nan"), "y0": 1.0}]) == "[]"
    assert _bbox_json([{"x0": float("inf"), "y0": 1.0}]) == "[]"
    assert _bbox_json({"x0": float("-inf")}) == "[]"


def test_p1_4_table_huge_preamble_and_wide_row_horizontal_split() -> None:
    header = [
        [{"text": "Col" + str(i) + "_" + "H" * 18} for i in range(40)]
    ]
    wide_row = [{"text": "ROW_KEY_0"}] + [{"text": f"v{i}_" + "x" * 140} for i in range(38)] + [{"text": "UNIQUE_TAIL_COL_VALUE"}]
    data = [wide_row] + [
        [{"text": f"SAMPLE_{r}"}, {"text": "100 MPa"}] + [{"text": "ok"}] * 38
        for r in range(1, 20)
    ] + [[{"text": "TAIL_SAMPLE_999"}, {"text": "250 MPa"}] + [{"text": "end"}] * 38]
    grid = {
        "caption": "Table W. " + "Wide header description " * 40,
        "header_row_count": 1,
        "cells": header + data,
    }
    doc_row = {"doc_id": "doc_wide", "doc_type": "PAPER", "polymer_family": "PA66", "file_name": "Wide.pdf"}
    block_row = {
        "block_id": "doc_wide_p1_table_1",
        "doc_id": "doc_wide",
        "page_no": 1,
        "block_type": "table",
        "section_path": "3. Tables",
        "table_grid_json": grid,
        "linked_footnote_text": "1 First footnote.\n10 Tenth footnote.",
        "bbox": [],
    }
    chunks = build_v2_parsed_chunks(block_row, doc_row, max_table_rows=10)
    combined = "\n".join(c.body_text for c in chunks)
    assert "UNIQUE_TAIL_COL_VALUE" in combined
    assert "TAIL_SAMPLE_999" in combined
    # Wide row horizontal continuation replays row key cell.
    tail_chunk = next(c for c in chunks if "UNIQUE_TAIL_COL_VALUE" in c.body_text)
    assert "ROW_KEY_0" in tail_chunk.body_text
    # Anchored footnote markers: marker "1" matches "1 " and does NOT match "10 ".
    from polymer_kb.sync.property_card import _filter_footnotes_for_markers

    assert _filter_footnotes_for_markers("1 First note.\n10 Tenth note.", {"1"}) == "1 First note."


def test_p2_literal_na_stripped_and_formula_split() -> None:
    rows = [
        _prop_row(
            "p_na",
            "tensile_strength",
            "Mechanical",
            "120",
            "MPa",
            si_lower=120.0,
            si_upper=120.0,
            si_unit="MPa",
            condition_state="N/A",
            test_standard_raw="N/A",
        )
    ]
    cards = build_v2_property_card_chunks(
        rows,
        grade_id="g_na",
        canonical_grade="PA66-NA",
        doc_id="d_na",
        polymer_family="PA66",
    )
    assert len(cards) == 1
    assert "N/A" not in cards[0].body_text

    # Large formula splits on \\ boundaries cleanly.
    big_formula = " \\\\ ".join(f"x_{i} = a_{i} + b_{i} + c_{i}" * 4 for i in range(40))
    f_chunks = build_v2_parsed_chunks(
        {
            "block_id": "doc_f_p1_formula_1",
            "doc_id": "doc_f",
            "page_no": 1,
            "block_type": "formula",
            "content_latex": big_formula,
            "bbox": [],
        },
        {"doc_id": "doc_f", "doc_type": "PAPER", "polymer_family": "PA66", "file_name": "F.pdf"},
        max_text_chars=400,
    )
    assert len(f_chunks) >= 2
    assert all(c.block_type == "formula" and c.is_noise is False for c in f_chunks)


def test_p1_5_6_7_8_milvus_v2_safety_and_parallel_rrf() -> None:
    from unittest.mock import MagicMock

    # 1. __new__ mock safety (mirrors test_wave7a_sync_and_importer.py)
    bare = MilvusIndexStore.__new__(MilvusIndexStore)
    assert bare.is_v2_schema is False
    assert bare._effective_filter_expr(RetrievalFilter(exclude_noise=True)) == (
        'is_searchable == true and scope_tag == "public"'
    )

    # 2. bind_alias / drop_alias frozen guard
    bare._client = MagicMock()
    with pytest.raises(ValueError, match="frozen v1"):
        bare.bind_alias(_FROZEN_COLLECTION, "safe_target")
    with pytest.raises(ValueError, match="frozen v1"):
        bare.bind_alias("safe_alias", _FROZEN_COLLECTION)
    with pytest.raises(ValueError, match="frozen v1"):
        bare.drop_alias(_FROZEN_COLLECTION)

    # 3. _index_params_v2 uses bm25_k1=1.2, bm25_b=0.4
    from polymer_kb.sync.milvus_store import _index_params_v2

    idx_client = MilvusClient(uri=get_settings().milvus_uri, timeout=10)
    try:
        params = _index_params_v2(idx_client)
        rendered = str(params)
        assert "0.4" in rendered
    finally:
        idx_client.close()

    # 4. _v2_bm25_fields routes single-letter code "V-0" to English BM25 too.
    assert "sparse_bm25_en" in MilvusIndexStore._v2_bm25_fields("阻燃 V-0 等级")

    # 5. list_chunk_ids strips is_noise on V1 collections safely.
    v1_store = MilvusIndexStore.__new__(MilvusIndexStore)
    v1_store._ready = True
    v1_store._ready_lock = __import__("threading").RLock()
    v1_store._timeout = 5
    v1_store._is_v2_schema = False
    v1_store.collection_name = "mock_v1"
    mock_iter = MagicMock()
    mock_iter.next.return_value = []
    mock_client = MagicMock()
    mock_client.query_iterator.return_value = mock_iter
    v1_store._client = mock_client
    v1_store.list_chunk_ids(RetrievalFilter(exclude_noise=True))
    called_filter = mock_client.query_iterator.call_args.kwargs["filter"]
    assert "is_noise" not in called_filter

    # 6. Parallel rank-RRF merge on mixed ZH+EN BM25 query.
    v2_mock = MilvusIndexStore.__new__(MilvusIndexStore)
    v2_mock._ready = True
    v2_mock._ready_lock = __import__("threading").RLock()
    v2_mock._timeout = 5
    v2_mock._is_v2_schema = True
    v2_mock._search_consistency_level = "Bounded"
    v2_mock.dense_dim = DENSE_DIM
    v2_mock.collection_name = "mock_v2"
    mc = MagicMock()

    def _search_side_effect(**kwargs: Any) -> list[list[dict[str, Any]]]:
        field = kwargs["anns_field"]
        if field == "sparse_bm25_zh":
            return [[
                {"id": "both", "distance": 10.0, "entity": {"chunk_id": "both", "doc_id": "d1", "block_id": "b1", "chunk_kind": "parsed_chunk", "block_type": "text", "doc_type": "PAPER", "polymer_family": "PA66", "page_no": 1, "bbox_json": "[]", "trust_level": "raw_fact", "is_searchable": True, "scope_tag": "public"}},
                {"id": "zh_only", "distance": 9.0, "entity": {"chunk_id": "zh_only", "doc_id": "d2", "block_id": "b2", "chunk_kind": "parsed_chunk", "block_type": "text", "doc_type": "PAPER", "polymer_family": "PA66", "page_no": 1, "bbox_json": "[]", "trust_level": "raw_fact", "is_searchable": True, "scope_tag": "public"}},
            ]]
        return [[
            {"id": "en_only", "distance": 100.0, "entity": {"chunk_id": "en_only", "doc_id": "d3", "block_id": "b3", "chunk_kind": "parsed_chunk", "block_type": "text", "doc_type": "PAPER", "polymer_family": "PA66", "page_no": 1, "bbox_json": "[]", "trust_level": "raw_fact", "is_searchable": True, "scope_tag": "public"}},
            {"id": "both", "distance": 90.0, "entity": {"chunk_id": "both", "doc_id": "d1", "block_id": "b1", "chunk_kind": "parsed_chunk", "block_type": "text", "doc_type": "PAPER", "polymer_family": "PA66", "page_no": 1, "bbox_json": "[]", "trust_level": "raw_fact", "is_searchable": True, "scope_tag": "public"}},
        ]]

    mc.search.side_effect = _search_side_effect
    v2_mock._client = mc
    res = v2_mock.channel_search("PA66 阻燃机理 DOPO", use_dense=False, use_bm25=True, use_exact=False)
    # "both" appears rank 1 in ZH and rank 2 in EN -> rank-RRF beats "en_only" despite raw 100.0 > 10.0!
    assert res[CHANNEL_BM25][0].chunk_id == "both"
    assert res[CHANNEL_BM25][0].score < 0.1  # RRF scale (~0.075), NOT raw 90/100


def test_p1_9_merge_cross_lingual_caps_child_slices_per_parent_block() -> None:
    from polymer_kb.query.retriever import merge_cross_lingual_hits

    branch = [
        _make_search_hit("b1#c0", "b1", 1.0),
        _make_search_hit("b1#c1", "b1", 0.99),
        _make_search_hit("b1#c2", "b1", 0.98),
        _make_search_hit("b1#c3", "b1", 0.97),
        _make_search_hit("b2_single", "b2", 0.90),
        _make_search_hit("b3_single", "b3", 0.85),
    ]
    merged = merge_cross_lingual_hits([branch], pre_rerank_doc_cap=5, limit=4)
    ids = [h.chunk_id for h in merged]
    assert ids.count("b1#c0") + ids.count("b1#c1") + ids.count("b1#c2") + ids.count("b1#c3") == 2
    assert "b2_single" in ids
    assert "b3_single" in ids


def test_p2_inspect_collection_schema_preserves_explicit_v2_fallback() -> None:
    from polymer_kb.sync.milvus_store import _inspect_collection_schema

    _lim, is_v2 = _inspect_collection_schema(object(), "missing_desc", default_is_v2=True)
    assert is_v2 is True


def test_round2_cjk_refs_and_en_boilerplate_noise() -> None:
    # Chinese reference heading with trailing colon + CJK numbered bibliography entry
    assert is_ingest_noise_block(
        "[12] 李曾辉，刘文琴，万屏南，等．...[J].化学研究与应用，2025，37(07)：1857-1863.",
        "参考文献：",
        block_type="text",
        doc_type="PAPER",
    )
    assert is_ingest_noise_block(
        "[12] 李曾辉，刘文琴，万屏南，等．...[J].化学研究与应用，2025，37(07)：1857-1863.",
        "讨论",
        block_type="text",
        doc_type="PAPER",
    )
    assert is_ingest_noise_block(
        "参考文献：",
        "参考文献：",
        block_type="text",
        doc_type="PAPER",
    )
    # English boilerplate without substantive verbs must stay flagged as noise
    assert is_ingest_noise_block(
        "This research was funded by the National Natural Science Foundation of China.",
        "Funding",
        block_type="text",
        doc_type="PAPER",
    )
    assert is_ingest_noise_block(
        "The following abbreviations are used in this manuscript:",
        "Abbreviations",
        block_type="text",
        doc_type="PAPER",
    )
    assert is_ingest_noise_block(
        "This article is an open access article distributed under the terms of the Creative Commons Attribution license.",
        "Copyright",
        block_type="text",
        doc_type="PAPER",
    )
    assert is_ingest_noise_block(
        "There are no conflicts to declare.",
        "Conflicts of Interest",
        block_type="text",
        doc_type="PAPER",
    )
    # Substantive sentences under boiler headers must remain clean (is_noise=False)
    assert not is_ingest_noise_block(
        "The reaction equation of the synthesis of the investigated poly(tetramethylene itaconate) (PBItc) is shown in Fig. 3.",
        "Eco conscious synthesis > Abbreviations",
        block_type="text",
        doc_type="PAPER",
    )
    assert not is_ingest_noise_block(
        "Supplementary materials were characterized by FTIR and TGA.",
        "3. Results",
        block_type="text",
        doc_type="PAPER",
    )
    assert not is_ingest_noise_block(
        "Funding of the new reactor enabled continuous melt compounding at 260 C.",
        "2. Methods",
        block_type="text",
        doc_type="PAPER",
    )
