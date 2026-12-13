"""S3-01: property cards, filter builder, Milvus 2.5.4, and the PG fallback."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace

import pytest

from polymer_kb.config import Settings, get_settings
from polymer_kb.db.connection import connect
from polymer_kb.domain.identity import extract_exact_tokens
from polymer_kb.ingestion.conflicts import property_card_chunk_id
from polymer_kb.sync import create_index_store
from polymer_kb.sync.filter_builder import MilvusFilterBuilder, RetrievalFilter
from polymer_kb.sync.milvus_store import MilvusIndexStore
from polymer_kb.sync.pg_fallback import PgLocalFallbackStore
from polymer_kb.sync.property_card import (
    FIELD_BYTE_LIMITS,
    ChunkDocument,
    build_parsed_chunk,
    build_property_card_chunk,
    prepare_chunk_document,
    render_property_card_line,
    render_property_card_text,
    truncate_utf8_bytes,
)

_REAL_DOCS = ("doc_366c0edd881c", "doc_44f9075302d6")
_MILVUS_COLLECTION = "s301_test_chunks"
_CARD_KW = {
    "canonical_grade": "Zytel 70G33L",
    "doc_id": "s301-doc",
    "polymer_family": "PA66",
    "manufacturer": "DuPont",
}
_FULL_LINE = (
    "tensile_strength: 185 MPa (SI: 185 MPa) | role=typical | "
    "std=ISO 527-2 (family=ISO 527, specimen=1A) | "
    "state=dry, temp=23C, rh=50%, load=1.8MPa, thick=4mm, freq=50Hz | "
    "[p.3, expert_verified]"
)


def _row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "prop_id": "s301-p1",
        "property_name_std": "tensile_strength",
        "raw_value_str": "185",
        "raw_unit": "MPa",
        "value_relation": "exact",
        "si_lower": 185.0,
        "si_upper": 185.0,
        "si_unit": "MPa",
        "enum_value_std": None,
        "value_role": "typical",
        "test_standard_raw": "ISO 527-2",
        "test_standard_family": "ISO 527",
        "specimen_code": "1A",
        "condition_state": "dry",
        "condition_temp_c": 23.0,
        "condition_humidity_pct": 50.0,
        "condition_load_mpa": 1.8,
        "condition_thickness_mm": 4.0,
        "condition_frequency_hz": 50.0,
        "evidence_page": 3,
        "trust_level": "expert_verified",
        "review_status": "approved",
        "conflict_group_id": None,
        "is_latest_revision": True,
    }
    row.update(overrides)
    return row


def _doc(doc_id: str, *, scope: str = "public", doc_type: str = "TDS") -> dict[str, str]:
    return {
        "doc_id": doc_id,
        "doc_type": doc_type,
        "polymer_family": "PA66",
        "scope_tag": scope,
    }


def _axis(index: int) -> list[float]:
    vector = [0.0] * 1024
    vector[index] = 1.0
    return vector


def _with_vector(chunk: ChunkDocument, vector: list[float]) -> ChunkDocument:
    return replace(chunk, dense_vector=vector)


def _real_doc_count() -> int:
    with connect() as conn:
        row = conn.execute(
            "SELECT count(*) FROM raw_documents WHERE doc_id IN (%s, %s)",
            _REAL_DOCS,
        ).fetchone()
    assert row is not None
    return int(row[0])


def _delete_s301_chunks() -> None:
    with connect() as conn:
        exists = conn.execute("SELECT to_regclass('public.pg_fallback_chunks')").fetchone()
        if exists is None or exists[0] is None:
            return
        conn.execute(
            """
            DELETE FROM pg_fallback_chunks
            WHERE starts_with(doc_id, 's301-')
               OR starts_with(chunk_id, 's301-')
               OR starts_with(block_id, 's301-')
               OR starts_with(chunk_id, 'card_s301-')
            """
        )
        conn.commit()


def _s301_chunk_count() -> int:
    with connect() as conn:
        exists = conn.execute("SELECT to_regclass('public.pg_fallback_chunks')").fetchone()
        if exists is None or exists[0] is None:
            return 0
        row = conn.execute(
            """
            SELECT count(*) FROM pg_fallback_chunks
            WHERE starts_with(doc_id, 's301-')
               OR starts_with(chunk_id, 's301-')
               OR starts_with(block_id, 's301-')
               OR starts_with(chunk_id, 'card_s301-')
            """
        ).fetchone()
    assert row is not None
    return int(row[0])


@pytest.fixture(scope="module")
def milvus_store() -> Iterator[MilvusIndexStore]:
    store = MilvusIndexStore(
        uri=get_settings().milvus_uri,
        collection_name=_MILVUS_COLLECTION,
    )
    try:
        if store.client.has_collection(_MILVUS_COLLECTION):
            store.client.drop_collection(_MILVUS_COLLECTION)
        store.ensure_ready()
        store.ensure_ready()
        yield store
    finally:
        remaining: list[str] = []
        try:
            if store.client.has_collection(_MILVUS_COLLECTION):
                store.client.drop_collection(_MILVUS_COLLECTION)
            remaining = list(store.client.list_collections())
        finally:
            store.close()
        assert _MILVUS_COLLECTION not in remaining


@pytest.fixture
def pg_store() -> Iterator[PgLocalFallbackStore]:
    before = _real_doc_count()
    store = PgLocalFallbackStore(database_url=get_settings().database_url)
    store.ensure_ready()
    _delete_s301_chunks()
    try:
        yield store
    finally:
        _delete_s301_chunks()
        store.close()
        assert _s301_chunk_count() == 0
        assert _real_doc_count() == before


def test_full_condition_line_matches_prd_template() -> None:
    assert render_property_card_line(_row()) == _FULL_LINE


def test_missing_conditions_render_na_and_never_zero() -> None:
    line = render_property_card_line(
        _row(
            condition_temp_c=None,
            condition_humidity_pct=None,
            condition_load_mpa=None,
            condition_thickness_mm=None,
            condition_frequency_hz=None,
            test_standard_raw=None,
            test_standard_family="",
            specimen_code=None,
            evidence_page=None,
            raw_value_str=None,
            raw_unit=None,
        )
    )
    assert "temp=N/AC" in line
    assert "rh=N/A%" in line
    assert "load=N/AMPa" in line
    assert "thick=N/Amm" in line
    assert "freq=N/AHz" in line
    assert "std=N/A " in line
    assert "family=N/A" in line
    assert "specimen=N/A" in line
    assert "[p.N/A, expert_verified]" in line
    assert "temp=0" not in line
    assert "rh=0" not in line
    assert "load=0" not in line
    assert "thick=0" not in line
    assert "freq=0" not in line


def test_explicit_zero_is_preserved() -> None:
    line = render_property_card_line(_row(condition_temp_c=0, condition_humidity_pct=0))
    assert "temp=0C" in line
    assert "rh=0%" in line


@pytest.mark.parametrize(
    ("relation", "lower", "upper", "enum_value", "expected"),
    [
        ("exact", 185.0, 185.0, None, "185"),
        ("range_closed", 100.0, 200.0, None, "[100, 200]"),
        ("gt", 220.0, None, None, ">220"),
        ("gte", 220.0, None, None, ">=220"),
        ("lt", None, 100.0, None, "<100"),
        ("lte", None, 100.0, None, "<=100"),
        ("approx", 185.0, 185.0, None, "~185"),
        ("enum", None, None, "V-0", "V-0"),
    ],
)
def test_si_bounds_cover_every_relation(
    relation: str,
    lower: float | None,
    upper: float | None,
    enum_value: str | None,
    expected: str,
) -> None:
    line = render_property_card_line(
        _row(
            value_relation=relation,
            si_lower=lower,
            si_upper=upper,
            enum_value_std=enum_value,
            si_unit="enum" if relation == "enum" else "MPa",
        )
    )
    unit = "enum" if relation == "enum" else "MPa"
    assert f"(SI: {expected} {unit})" in line


@pytest.mark.parametrize(
    "overrides",
    [
        {"value_role": "min"},
        {"value_role": "max"},
        {"value_role": "unspecified"},
        {"review_status": "pending_review", "trust_level": "model_extracted"},
        {
            "review_status": "conflict",
            "trust_level": "model_extracted",
            "conflict_group_id": "s301-cg",
        },
        {"review_status": "rejected"},
        {"review_status": "superseded"},
        {"is_latest_revision": False},
        {"conflict_group_id": "s301-cg"},
    ],
)
def test_card_text_rejects_non_admissible_rows(overrides: dict[str, object]) -> None:
    assert render_property_card_text([_row(**overrides)], **_CARD_KW) is None
    assert (
        build_property_card_chunk(
            [_row(**overrides)],
            grade_id="s301-grade",
            doc_id="s301-doc",
            canonical_grade="Zytel 70G33L",
            doc_type="TDS",
            polymer_family="PA66",
            scope_tag="public",
        )
        is None
    )


def test_card_keeps_only_typical_and_nominal_and_sorts() -> None:
    kept_nominal = _row(
        prop_id="s301-nominal",
        property_name_std="density",
        value_role="nominal",
        raw_value_str="1.14",
        raw_unit="g/cm3",
        si_lower=1.14,
        si_upper=1.14,
        si_unit="g/cm3",
    )
    kept_typical = _row(prop_id="s301-typical")
    rows = [
        _row(value_role="min", prop_id="s301-min"),
        _row(value_role="max", prop_id="s301-max"),
        kept_typical,
        _row(review_status="pending_review", trust_level="model_extracted"),
        kept_nominal,
    ]
    forward = render_property_card_text(rows, **_CARD_KW)
    backward = render_property_card_text(list(reversed(rows)), **_CARD_KW)
    assert forward == backward
    assert forward is not None
    lines = forward.splitlines()
    assert lines[0].startswith("density:")
    assert "role=nominal" in lines[0]
    assert lines[1] == _FULL_LINE
    assert "role=min" not in forward
    assert "role=max" not in forward


def test_property_card_chunk_tokens_and_trust() -> None:
    chunk = build_property_card_chunk(
        [_row(), _row(prop_id="s301-p2", property_name_std="density")],
        grade_id="s301-grade",
        doc_id="s301-doc",
        canonical_grade="Zytel 70G33L",
        doc_type="TDS",
        polymer_family="PA66",
        scope_tag="public",
        manufacturer="DuPont",
        alias_registry={"FOO70": ["Zytel 70G33L"]},
    )
    assert chunk is not None
    assert chunk.chunk_id == property_card_chunk_id("s301-grade", "s301-doc")
    assert chunk.chunk_kind == "property_card"
    assert chunk.block_type == "card"
    assert chunk.block_id == ""
    assert chunk.is_searchable is True
    assert chunk.trust_level == "expert_verified"
    assert chunk.page_no == 3
    assert chunk.header_context == "Zytel 70G33L | PA66 | DuPont | s301-doc"
    assert chunk.searchable_text.startswith(f"{chunk.header_context}\n")
    assert "Zytel 70G33L" in chunk.searchable_text
    assert "PA66" in chunk.searchable_text
    assert "DuPont" in chunk.searchable_text
    assert chunk.body_text.startswith("density:")
    assert "DuPont" not in chunk.body_text
    tokens = chunk.exact_tokens.split()
    assert "70G33L" in tokens
    assert "70G33" not in tokens
    registry = {"FOO70": ["Zytel 70G33L"]}
    direct = extract_exact_tokens(chunk.searchable_text, registry)
    prefixed = extract_exact_tokens(f"Zytel 70G33L {chunk.searchable_text}", registry)
    assert direct == prefixed
    assert chunk.exact_tokens == " ".join(direct)
    blank_maker = build_property_card_chunk(
        [_row()],
        grade_id="s301-grade",
        doc_id="s301-doc",
        canonical_grade="Zytel 70G33L",
        doc_type="TDS",
        polymer_family="PA66",
        scope_tag="public",
        manufacturer="  ",
    )
    assert blank_maker is not None
    assert blank_maker.header_context == "Zytel 70G33L | PA66 | s301-doc"
    mixed = build_property_card_chunk(
        [
            _row(),
            _row(
                prop_id="s301-model",
                property_name_std="hdt",
                trust_level="model_extracted",
                review_status="auto_approved",
            ),
        ],
        grade_id="s301-grade",
        doc_id="s301-doc",
        canonical_grade="Zytel 70G33L",
        doc_type="TDS",
        polymer_family="PA66",
        scope_tag="public",
    )
    assert mixed is not None
    assert mixed.trust_level == "model_extracted"


def test_utf8_truncation_keeps_cjk_characters_intact() -> None:
    clipped = truncate_utf8_bytes("测" * 10, 8)
    assert clipped == "测" * 2
    assert len(clipped.encode("utf-8")) == 6
    doc = _doc("s301-doc-cjk")
    chunk = build_parsed_chunk(
        {
            "block_id": "s301-cjk",
            "block_type": "table",
            "page_no": 1,
            "content_text": "测" * 4000,
            "section_path": "节" * 800,
            "linked_footnote_text": "注" * 1000,
            "bbox": [],
            "table_grid_json": {"has_valid_header": False, "cells": []},
        },
        doc,
    )
    assert len(chunk.body_text.encode("utf-8")) <= FIELD_BYTE_LIMITS["body_text"]
    assert len(chunk.footnote_text.encode("utf-8")) <= FIELD_BYTE_LIMITS["footnote_text"]
    assert len(chunk.header_context.encode("utf-8")) <= FIELD_BYTE_LIMITS["header_context"]
    assert len(chunk.searchable_text.encode("utf-8")) <= FIELD_BYTE_LIMITS["searchable_text"]
    assert len(chunk.exact_tokens.encode("utf-8")) <= FIELD_BYTE_LIMITS["exact_tokens"]
    chunk.body_text.encode("utf-8").decode("utf-8")
    oversized = replace(chunk, chunk_id="s" * 111)
    with pytest.raises(ValueError, match="chunk_id"):
        prepare_chunk_document(oversized)


def test_parsed_table_footnote_and_block_type_mapping() -> None:
    doc = _doc("s301-doc-table", doc_type="PAPER")
    table = build_parsed_chunk(
        {
            "block_id": "s301-table",
            "block_type": "table",
            "page_no": 2,
            "content_text": "Property | Value\nTensile | 185",
            "section_path": "3 Mechanical",
            "caption": "Table 1. Mechanical",
            "linked_footnote_text": "1) dry as molded",
            "bbox": [{"page": 2, "coords": [0, 0, 10, 10]}],
            "table_grid_json": {
                "has_valid_header": True,
                "header_row_count": 1,
                "caption": "Table 1. Mechanical",
                "cells": [[{"text": "Property"}, {"text": "Value"}]],
            },
        },
        doc,
    )
    assert table.chunk_kind == "parsed_chunk"
    assert table.block_type == "table"
    assert table.footnote_text == "1) dry as molded"
    assert table.trust_level == "raw_fact"
    assert table.canonical_grade == ""
    assert "3 Mechanical" in table.header_context
    assert "Table 1. Mechanical" in table.header_context
    assert "Property | Value" in table.header_context
    assert "1) dry as molded" in table.searchable_text
    assert table.exact_tokens == " ".join(extract_exact_tokens(table.searchable_text))
    empty_note = build_parsed_chunk(
        {
            "block_id": "s301-table-empty-note",
            "block_type": "table",
            "page_no": 1,
            "content_text": "only body",
            "linked_footnote_text": None,
            "bbox": [],
        },
        doc,
    )
    assert empty_note.footnote_text == ""
    heading = build_parsed_chunk(
        {
            "block_id": "s301-heading",
            "block_type": "heading",
            "page_no": 1,
            "content_text": "Introduction",
            "bbox": [],
        },
        doc,
    )
    assert heading.block_type == "text"
    footnote = build_parsed_chunk(
        {
            "block_id": "s301-footnote-block",
            "block_type": "footnote",
            "page_no": 1,
            "content_text": "a note",
            "bbox": [],
        },
        doc,
    )
    assert footnote.block_type == "text"
    formula = build_parsed_chunk(
        {
            "block_id": "s301-formula",
            "block_type": "formula",
            "page_no": 4,
            "content_text": "ignored",
            "content_latex": r"E = mc^2",
            "bbox": [],
        },
        doc,
    )
    assert formula.block_type == "formula"
    assert formula.body_text == r"E = mc^2"


def test_filter_escapes_quotes_backslashes_and_newlines() -> None:
    grade = 'Zytel "70G33L" \\ test'
    expr = MilvusFilterBuilder().eq("canonical_grade", grade).build()
    assert expr == 'canonical_grade == "Zytel \\"70G33L\\" \\\\ test"'
    newline = MilvusFilterBuilder().eq("doc_id", "a\nb\x00c\rd").build()
    assert newline == 'doc_id == "a\\nbc\\rd"'
    assert "\n" not in newline
    assert "\r" not in newline
    assert "\x00" not in newline


def test_filter_rejects_unknown_fields_and_raw_strings() -> None:
    builder = MilvusFilterBuilder()
    with pytest.raises(ValueError):
        builder.eq("searchable_text", "injected")
    with pytest.raises(ValueError):
        builder.eq("chunk_id OR 1==1", "x")
    with pytest.raises(ValueError):
        builder.gte("scope_tag", 1)
    with pytest.raises(ValueError):
        builder.eq("page_no", "3")
    with pytest.raises(ValueError):
        builder.eq("is_searchable", "true")
    with pytest.raises(ValueError):
        builder.in_list("chunk_id", [])
    with pytest.raises(ValueError):
        builder.raw_and('chunk_id == "a" OR true')
    with pytest.raises(ValueError):
        MilvusFilterBuilder().raw_and(("expr", "doc_id", "a"))


def test_default_filter_enforces_searchable_scope_and_id_lists() -> None:
    assert RetrievalFilter().to_milvus_expr() == (
        'is_searchable == true and scope_tag == "public"'
    )
    expr = RetrievalFilter(
        block_ids=("s301-b1", 's301-"b2"'),
        chunk_ids=("s301-c1",),
        chunk_kinds=("parsed_chunk", "property_card"),
    ).to_milvus_expr()
    assert 'is_searchable == true' in expr
    assert 'scope_tag == "public"' in expr
    assert 'block_id in ["s301-b1", "s301-\\"b2\\""]' in expr
    assert 'chunk_id in ["s301-c1"]' in expr
    assert 'chunk_kind in ["parsed_chunk", "property_card"]' in expr
    bounded = (
        MilvusFilterBuilder()
        .gte("page_no", 2)
        .lte("page_no", 9)
        .neq("chunk_kind", "property_card")
        .raw_and(MilvusFilterBuilder().eq("doc_type", "TDS"))
        .raw_and(("eq", "polymer_family", "PA66"))
        .build()
    )
    assert bounded == (
        'page_no >= 2 and page_no <= 9 and chunk_kind != "property_card" '
        'and doc_type == "TDS" and polymer_family == "PA66"'
    )


def test_factory_selects_backend_from_settings() -> None:
    fallback = create_index_store(Settings(retrieval_backend="pg_local_fallback"))
    assert isinstance(fallback, PgLocalFallbackStore)
    fallback.close()
    milvus = create_index_store(Settings(retrieval_backend="milvus"))
    assert isinstance(milvus, MilvusIndexStore)
    assert milvus.collection_name == get_settings().milvus_collection_name
    milvus.close()


def test_milvus_collection_schema(milvus_store: MilvusIndexStore) -> None:
    desc = milvus_store.client.describe_collection(_MILVUS_COLLECTION)
    fields = {field["name"]: field for field in desc["fields"]}
    assert {
        "chunk_id",
        "dense_vector",
        "searchable_text",
        "sparse_bm25",
        "exact_tokens",
        "sparse_exact",
        "header_context",
        "body_text",
        "footnote_text",
        "chunk_kind",
        "block_type",
        "doc_id",
        "block_id",
        "doc_type",
        "polymer_family",
        "canonical_grade",
        "page_no",
        "bbox_json",
        "trust_level",
        "is_searchable",
        "scope_tag",
    } <= set(fields)
    assert int(fields["dense_vector"]["params"]["dim"]) == 1024
    assert int(fields["searchable_text"]["params"]["max_length"]) == 8192
    assert int(fields["exact_tokens"]["params"]["max_length"]) == 2048
    assert int(fields["footnote_text"]["params"]["max_length"]) == 2048
    assert int(fields["body_text"]["params"]["max_length"]) == 6144
    assert int(fields["header_context"]["params"]["max_length"]) == 1024
    assert int(fields["chunk_id"]["params"]["max_length"]) == 110
    searchable = json.loads(fields["searchable_text"]["params"]["analyzer_params"])
    exact = json.loads(fields["exact_tokens"]["params"]["analyzer_params"])
    assert searchable == {"type": "chinese"}
    assert exact == {"tokenizer": "whitespace"}
    assert str(fields["exact_tokens"]["params"].get("enable_match")).lower() == "true"
    assert desc.get("consistency_level") in (0, "Strong")
    function_blob = json.dumps(desc.get("functions"), default=str)
    assert "searchable_text" in function_blob and "sparse_bm25" in function_blob
    assert "exact_tokens" in function_blob and "sparse_exact" in function_blob
    described = [
        milvus_store.client.describe_index(_MILVUS_COLLECTION, index_name)
        for index_name in milvus_store.client.list_indexes(_MILVUS_COLLECTION)
    ]
    serialized = json.dumps(described)
    assert "HNSW" in serialized
    assert "COSINE" in serialized
    assert "SPARSE_INVERTED_INDEX" in serialized
    assert serialized.count("BM25") >= 2


def test_milvus_upsert_search_scope_and_exact_tokens(milvus_store: MilvusIndexStore) -> None:
    doc_id = "s301-milvus-main"
    english = _with_vector(
        build_parsed_chunk(
            {
                "block_id": "s301-en",
                "block_type": "text",
                "page_no": 1,
                "content_text": "Glass fiber raises tensile strength of Zytel 70G33L",
                "bbox": [],
            },
            _doc(doc_id),
        ),
        _axis(0),
    )
    chinese = _with_vector(
        build_parsed_chunk(
            {
                "block_id": "s301-zh",
                "block_type": "text",
                "page_no": 2,
                "content_text": "玻纤增强尼龙的拉伸强度明显高于基体树脂",
                "bbox": [],
            },
            _doc(doc_id, doc_type="PAPER"),
        ),
        _axis(1),
    )
    table = _with_vector(
        build_parsed_chunk(
            {
                "block_id": "s301-milvus-table",
                "block_type": "table",
                "page_no": 3,
                "content_text": "Tensile strength of 70G33 is 70 MPa",
                "section_path": "Mechanical",
                "linked_footnote_text": "Measured on dry specimens",
                "bbox": [],
                "table_grid_json": {
                    "has_valid_header": True,
                    "header_row_count": 1,
                    "cells": [[{"text": "Property"}, {"text": "Value"}]],
                },
            },
            _doc(doc_id),
        ),
        _axis(2),
    )
    card = build_property_card_chunk(
        [_row()],
        grade_id="s301-grade",
        doc_id=doc_id,
        canonical_grade="Zytel 70G33L",
        doc_type="TDS",
        polymer_family="PA66",
        scope_tag="public",
        manufacturer="DuPont",
    )
    assert card is not None
    assert "Zytel 70G33L" in card.searchable_text
    assert "PA66" in card.searchable_text
    assert "DuPont" in card.searchable_text
    assert "DuPont" not in card.body_text
    card = _with_vector(card, _axis(3))
    internal = _with_vector(
        build_parsed_chunk(
            {
                "block_id": "s301-internal",
                "block_type": "text",
                "page_no": 1,
                "content_text": "internal Zytel 70G33L note",
                "bbox": [],
            },
            _doc("s301-milvus-internal", scope="internal"),
        ),
        _axis(4),
    )
    hidden = _with_vector(
        build_parsed_chunk(
            {
                "block_id": "s301-hidden",
                "block_type": "text",
                "page_no": 1,
                "content_text": "hidden Zytel 70G33L note",
                "bbox": [],
            },
            _doc("s301-milvus-hidden"),
        ),
        _axis(5),
    )
    hidden = replace(hidden, is_searchable=False)
    quoted = _with_vector(
        build_parsed_chunk(
            {
                "block_id": "s301-quoted",
                "block_type": "text",
                "page_no": 1,
                "content_text": "quoted grade row",
                "bbox": [],
            },
            _doc("s301-milvus-quoted"),
        ),
        _axis(6),
    )
    quoted = replace(quoted, canonical_grade='Zytel "70G33L" \\ test')
    milvus_store.upsert_chunks([english, chinese, table, card, internal, hidden, quoted])

    stored = {item.chunk_id: item for item in milvus_store.get_chunks([table.chunk_id, card.chunk_id])}
    assert stored[table.chunk_id].footnote_text == "Measured on dry specimens"
    assert "Property | Value" in stored[table.chunk_id].header_context
    assert stored[card.chunk_id].chunk_kind == "property_card"
    assert "temp=23C" in stored[card.chunk_id].body_text
    assert "DuPont" in stored[card.chunk_id].searchable_text
    assert "PA66" in stored[card.chunk_id].header_context

    long_hits = milvus_store.hybrid_search(
        "70G33L",
        retrieval_filter=RetrievalFilter(doc_id=doc_id),
        use_dense=False,
        use_bm25=False,
        use_exact=True,
    )
    long_ids = {hit.chunk_id for hit in long_hits}
    assert english.chunk_id in long_ids
    assert card.chunk_id in long_ids
    assert table.chunk_id not in long_ids
    short_hits = milvus_store.hybrid_search(
        "70G33",
        retrieval_filter=RetrievalFilter(doc_id=doc_id),
        use_dense=False,
        use_bm25=False,
        use_exact=True,
    )
    short_ids = {hit.chunk_id for hit in short_hits}
    assert table.chunk_id in short_ids
    assert english.chunk_id not in short_ids
    assert card.chunk_id not in short_ids
    leaked = milvus_store.hybrid_search(
        "70G33L",
        use_dense=False,
        use_bm25=False,
        use_exact=True,
    )
    leaked_ids = {hit.chunk_id for hit in leaked}
    assert internal.chunk_id not in leaked_ids
    assert hidden.chunk_id not in leaked_ids
    internal_hits = milvus_store.hybrid_search(
        "70G33L",
        retrieval_filter=RetrievalFilter(caller_scope_filter="internal"),
        use_dense=False,
        use_bm25=False,
        use_exact=True,
    )
    assert {hit.chunk_id for hit in internal_hits} == {internal.chunk_id}
    hidden_hits = milvus_store.hybrid_search(
        "70G33L",
        retrieval_filter=RetrievalFilter(is_searchable=False, doc_id="s301-milvus-hidden"),
        use_dense=False,
        use_bm25=False,
        use_exact=True,
    )
    assert [hit.chunk_id for hit in hidden_hits] == [hidden.chunk_id]

    zh_hits = milvus_store.hybrid_search(
        "拉伸强度",
        retrieval_filter=RetrievalFilter(doc_id=doc_id),
        use_dense=False,
        use_bm25=True,
        use_exact=False,
    )
    assert zh_hits and zh_hits[0].chunk_id == chinese.chunk_id
    en_hits = milvus_store.hybrid_search(
        "tensile",
        retrieval_filter=RetrievalFilter(doc_id=doc_id),
        use_dense=False,
        use_bm25=True,
        use_exact=False,
    )
    assert english.chunk_id in {hit.chunk_id for hit in en_hits}
    maker_hits = milvus_store.hybrid_search(
        "Zytel DuPont PA66",
        retrieval_filter=RetrievalFilter(doc_id=doc_id),
        use_dense=False,
        use_bm25=True,
        use_exact=False,
    )
    assert card.chunk_id in {hit.chunk_id for hit in maker_hits}

    dense_hits = milvus_store.hybrid_search(
        "unused",
        query_vector=_axis(1),
        retrieval_filter=RetrievalFilter(doc_id=doc_id),
        use_dense=True,
        use_bm25=False,
        use_exact=False,
        top_k=4,
    )
    assert dense_hits[0].chunk_id == chinese.chunk_id
    assert dense_hits[0].channels == ("dense",)

    hybrid_hits = milvus_store.hybrid_search(
        "拉伸强度 tensile 70G33L",
        query_vector=_axis(0),
        retrieval_filter=RetrievalFilter(doc_id=doc_id),
        use_dense=True,
        use_bm25=True,
        use_exact=True,
        rrf_k=60,
        top_k=4,
    )
    assert hybrid_hits
    assert set(hybrid_hits[0].channels) == {"dense", "bm25", "exact"}
    assert internal.chunk_id not in {hit.chunk_id for hit in hybrid_hits}

    quoted_ids = milvus_store.list_chunk_ids(
        RetrievalFilter(
            doc_id="s301-milvus-quoted",
            canonical_grade='Zytel "70G33L" \\ test',
        )
    )
    assert quoted_ids == [quoted.chunk_id]
    listed = milvus_store.list_chunk_ids(
        RetrievalFilter(doc_id=doc_id),
        chunk_kind="property_card",
    )
    assert listed == [card.chunk_id]

    milvus_store.delete_chunks([chinese.chunk_id])
    assert milvus_store.get_chunks([chinese.chunk_id]) == []
    assert chinese.chunk_id not in milvus_store.list_chunk_ids(RetrievalFilter(doc_id=doc_id))
    milvus_store.delete_chunks([])
    assert milvus_store.hybrid_search("x", use_dense=False, use_bm25=False, use_exact=False) == []

    escaped = MilvusFilterBuilder().eq("doc_id", "a\nb\"c\\d").build()
    parsed = milvus_store.client.query(
        collection_name=_MILVUS_COLLECTION,
        filter=escaped,
        output_fields=["chunk_id"],
        consistency_level="Strong",
    )
    assert parsed == []


def test_pg_fallback_matches_milvus_search_rules(pg_store: PgLocalFallbackStore) -> None:
    doc_id = "s301-pg-main"
    english = _with_vector(
        build_parsed_chunk(
            {
                "block_id": "s301-pg-en",
                "block_type": "text",
                "page_no": 1,
                "content_text": "Glass fiber raises tensile strength of Zytel 70G33L",
                "bbox": [],
            },
            _doc(doc_id),
        ),
        _axis(0),
    )
    short = _with_vector(
        build_parsed_chunk(
            {
                "block_id": "s301-pg-short",
                "block_type": "text",
                "page_no": 2,
                "content_text": "baseline grade 70G33 tensile strength",
                "bbox": [],
            },
            _doc(doc_id),
        ),
        _axis(1),
    )
    table = _with_vector(
        build_parsed_chunk(
            {
                "block_id": "s301-pg-table",
                "block_type": "table",
                "page_no": 3,
                "content_text": "Property Value",
                "linked_footnote_text": "footnote stays on the table",
                "bbox": [],
                "table_grid_json": {
                    "has_valid_header": True,
                    "header_row_count": 1,
                    "cells": [[{"text": "Property"}]],
                },
            },
            _doc(doc_id),
        ),
        _axis(2),
    )
    internal = _with_vector(
        build_parsed_chunk(
            {
                "block_id": "s301-pg-internal",
                "block_type": "text",
                "page_no": 1,
                "content_text": "internal Zytel 70G33L note",
                "bbox": [],
            },
            _doc("s301-pg-internal", scope="internal"),
        ),
        _axis(3),
    )
    hidden = replace(
        _with_vector(
            build_parsed_chunk(
                {
                    "block_id": "s301-pg-hidden",
                    "block_type": "text",
                    "page_no": 1,
                    "content_text": "hidden Zytel 70G33L note",
                    "bbox": [],
                },
                _doc("s301-pg-hidden"),
            ),
            _axis(4),
        ),
        is_searchable=False,
    )
    pg_store.upsert_chunks([english, short, table, internal, hidden])
    stored = pg_store.get_chunks([table.chunk_id])
    assert stored[0].footnote_text == "footnote stays on the table"

    long_hits = pg_store.hybrid_search(
        "70G33L",
        retrieval_filter=RetrievalFilter(doc_id=doc_id),
        use_dense=False,
        use_bm25=False,
        use_exact=True,
    )
    assert {hit.chunk_id for hit in long_hits} == {english.chunk_id}
    short_hits = pg_store.hybrid_search(
        "70G33",
        retrieval_filter=RetrievalFilter(doc_id=doc_id),
        use_dense=False,
        use_bm25=False,
        use_exact=True,
    )
    assert {hit.chunk_id for hit in short_hits} == {short.chunk_id}
    public = pg_store.hybrid_search("70G33L", use_dense=False, use_bm25=False, use_exact=True)
    public_ids = {hit.chunk_id for hit in public}
    assert english.chunk_id in public_ids
    assert internal.chunk_id not in public_ids
    assert hidden.chunk_id not in public_ids
    internal_hits = pg_store.hybrid_search(
        "70G33L",
        retrieval_filter=RetrievalFilter(caller_scope_filter="internal"),
        use_dense=False,
        use_bm25=False,
        use_exact=True,
    )
    assert [hit.chunk_id for hit in internal_hits] == [internal.chunk_id]

    pg_store.delete_chunks([short.chunk_id])
    assert pg_store.get_chunks([short.chunk_id]) == []
    assert short.chunk_id not in pg_store.list_chunk_ids(RetrievalFilter(doc_id=doc_id))
    pg_store.delete_chunks([])


def test_pg_rrf_k60_changes_rank(pg_store: PgLocalFallbackStore) -> None:
    doc_id = "s301-pg-rrf"
    vector_doc = _with_vector(
        build_parsed_chunk(
            {
                "block_id": "s301-pg-rrf-a",
                "block_type": "text",
                "page_no": 1,
                "content_text": "unrelated filler words",
                "bbox": [],
            },
            _doc(doc_id),
        ),
        _axis(0),
    )
    text_doc = _with_vector(
        build_parsed_chunk(
            {
                "block_id": "s301-pg-rrf-b",
                "block_type": "text",
                "page_no": 2,
                "content_text": "Zytel 70G33L tensile strength",
                "bbox": [],
            },
            _doc(doc_id),
        ),
        _axis(1),
    )
    pg_store.upsert_chunks([vector_doc, text_doc])
    filt = RetrievalFilter(doc_id=doc_id)
    dense = pg_store.hybrid_search(
        "Zytel 70G33L tensile strength",
        query_vector=_axis(0),
        retrieval_filter=filt,
        use_dense=True,
        use_bm25=False,
        use_exact=False,
    )
    assert [hit.chunk_id for hit in dense] == [vector_doc.chunk_id, text_doc.chunk_id]
    assert dense[0].score == pytest.approx(1.0)
    assert dense[1].score == pytest.approx(0.0)
    assert dense[0].channels == ("dense",)

    fused = pg_store.hybrid_search(
        "Zytel 70G33L tensile strength",
        query_vector=_axis(0),
        retrieval_filter=filt,
        use_dense=True,
        use_bm25=True,
        use_exact=True,
        rrf_k=60,
    )
    assert [hit.chunk_id for hit in fused] == [text_doc.chunk_id, vector_doc.chunk_id]
    assert fused[0].channels == ("dense", "bm25", "exact")
    assert fused[1].channels == ("dense",)
    assert fused[0].score == pytest.approx(1 / 62 + 1 / 61 + 1 / 61)
    assert fused[1].score == pytest.approx(1 / 61)
