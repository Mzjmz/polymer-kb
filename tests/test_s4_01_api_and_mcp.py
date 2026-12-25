"""S4-01: FastAPI and FastMCP over one service.

Offline tests never open PostgreSQL or Milvus. Live tests use the ``s401-``
prefix and collection ``s401_test_chunks``. They must not drop
``polymer_knowledge_chunks`` or delete real documents.
"""

from __future__ import annotations

import asyncio
import hashlib
import subprocess
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from fastmcp import FastMCP
from fastmcp.exceptions import ValidationError
from psycopg.types.json import Jsonb

from polymer_kb.api.app import create_app
from polymer_kb.api.service import PolymerKBService
from polymer_kb.config import get_settings
from polymer_kb.db.connection import connect
from polymer_kb.ingestion.conflicts import property_card_chunk_id
from polymer_kb.ingestion.grade_resolver import alias_key
from polymer_kb.mcp.server import create_mcp_server
from polymer_kb.query.models import (
    CellCitation,
    ConditionBucketGroup,
    ConditionEcho,
    GatedPropertyFact,
    GatedQueryResult,
)
from polymer_kb.query.retriever import HybridRetriever
from polymer_kb.sync.filter_builder import RetrievalFilter
from polymer_kb.sync.milvus_store import MilvusIndexStore, SearchHit
from polymer_kb.sync.property_card import build_parsed_chunk, build_property_card_chunk

_REAL_DOCS = ("doc_366c0edd881c", "doc_44f9075302d6")
_REAL_COLLECTION = "polymer_knowledge_chunks"
_COLLECTION = "s401_test_chunks"
_DIM = 1024
_MECH = "为什么玻纤会提高拉伸模量、降低冲击强度？"
_COMPOUND = "筛选拉伸强度 >= 150 MPa 的 PA66 牌号，并解释为什么玻纤增强能提高拉伸强度？"
_UNPARSEABLE = "筛选满足 >= 150 MPa 的未知玄学指标牌号"
_ROOT = str(Path(__file__).resolve().parents[1])

GRADE_BASE = "s401-g-base"
GRADE_COLOR = "s401-g-color"
GRADE_PC = "s401-g-pc"
GRADE_BUCKET = "s401-g-bucket"
GRADE_CROSS = "s401-g-cross"
GRADE_SAME = "s401-g-same"
GRADE_HIDDEN = "s401-g-hidden"
GRADE_REV = "s401-g-rev"
CANON_BASE = "s401-Zytel 70G33L"
CANON_COLOR = "s401-Zytel 70G33L NC010"
CANON_PC = "s401-PC 1234"
CANON_BUCKET = "s401-Grade Buckets"
CANON_CROSS = "s401-Grade Cross"
CANON_SAME = "s401-Grade SameDoc"
CANON_HIDDEN = "s401-Grade Hidden"
CANON_REV = "s401-Grade Rev"
ALIAS_BASE = "s401-Alias Base"
ALIAS_UNAPPROVED = "s401-Unapproved Fold"

DOC_ECHO = "s401-doc-echo"
DOC_BUCKET = "s401-doc-bucket"
DOC_CROSS_A = "s401-doc-cross-a"
DOC_CROSS_B = "s401-doc-cross-b"
DOC_SAME = "s401-doc-same"
DOC_HIDDEN = "s401-doc-hidden"
DOC_REV_V1 = "s401-doc-rev-v1"
DOC_REV_V2 = "s401-doc-rev-v2"
DOC_REV_INTERNAL = "s401-doc-rev-internal"
GROUP_REV = "s401-group-rev"

BLOCK_ECHO = "s401-block-echo"
BLOCK_BUCKET = "s401-block-bucket"
BLOCK_CROSS_A = "s401-block-cross-a"
BLOCK_CROSS_B = "s401-block-cross-b"
BLOCK_SAME = "s401-block-same"
BLOCK_HIDDEN = "s401-block-hidden"
BLOCK_DECOY = "s401-block-decoy"
BLOCK_PAPER = "s401-block-paper"
BLOCK_PC = "s401-block-pc"
BLOCK_REV_V1_A = "s401-block-rev-v1-a"
BLOCK_REV_V1_B = "s401-block-rev-v1-b"
BLOCK_REV_V2 = "s401-block-rev-v2"
BLOCK_REV_INTERNAL = "s401-block-rev-internal"

PROP_180 = "s401-prop-echo-180"
PROP_190 = "s401-prop-echo-190"
PROP_PENDING = "s401-prop-pending"
PROP_REJECTED = "s401-prop-rejected"
PROP_BUCKET_23 = "s401-prop-bucket-23"
PROP_BUCKET_80 = "s401-prop-bucket-80"
PROP_CROSS_STR = "s401-prop-cross-str"
PROP_CROSS_MOD = "s401-prop-cross-mod"
PROP_SAME_STR = "s401-prop-same-str"
PROP_SAME_MOD = "s401-prop-same-mod"
PROP_HIDDEN = "s401-prop-hidden"
PROP_REV_OLD = "s401-prop-rev-old"
PROP_REV_NEW = "s401-prop-rev-new"
SECRET = "s401-INTERNAL-SECRET"
FOOTNOTE = "s401 footnote 1) dry as molded"
_BBOX = [{"page": 2, "coords": [0.1, 0.2, 0.3, 0.4]}]
_GRID = {
    "has_valid_header": True,
    "header_row_count": 1,
    "cells": [["Property", "Value"], ["Tensile strength", "180"]],
}
_CONDITION_KEYS = (
    "test_standard_raw",
    "test_standard_family",
    "specimen_code",
    "condition_state",
    "condition_temp_c",
    "condition_humidity_pct",
    "condition_load_mpa",
    "condition_load_kg",
    "condition_direction",
    "condition_thickness_mm",
    "condition_frequency_hz",
    "condition_extra_json",
)
_CITATION_KEYS = (
    "doc_id",
    "block_id",
    "evidence_quote",
    "evidence_page",
    "evidence_bbox",
    "source_row_idx",
    "source_col_idx",
    "bound_col_header",
    "bound_footnote_markers",
)
_AUDIT_KEYS = (
    "prop_id",
    "review_status",
    "trust_level",
    "conflict_group_id",
    "is_latest_revision",
    "doc_revision",
    "value_role",
)
_TOOL_NAMES = (
    "get_evidence_source",
    "query_structured_properties",
    "resolve_material_entity",
    "search_literature_evidence",
)
_QUERY_FIELDS = (
    "predicates",
    "grade",
    "polymer_family",
    "manufacturer",
    "allow_cross_doc_join",
    "caller_scope_filter",
    "min_trust_level",
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _unit() -> list[float]:
    raw = [0.0] * _DIM
    raw[0] = 1.0
    return raw


def _hit(**overrides: Any) -> SearchHit:
    data: dict[str, Any] = {
        "chunk_id": "chunk-1",
        "score": 0.5,
        "chunk_kind": "parsed_chunk",
        "block_type": "text",
        "doc_id": "doc-1",
        "block_id": "chunk-1",
        "doc_type": "TDS",
        "polymer_family": "PA66",
        "canonical_grade": "",
        "page_no": 1,
        "bbox_json": "[]",
        "trust_level": "raw_fact",
        "is_searchable": True,
        "scope_tag": "public",
        "header_context": "header",
        "body_text": "body",
        "footnote_text": "",
        "searchable_text": "body",
        "exact_tokens": "",
        "channels": ("dense",),
    }
    data.update(overrides)
    return SearchHit(**data)


def _hit_matches(hit: SearchHit, filt: RetrievalFilter) -> bool:
    if hit.is_searchable != filt.is_searchable:
        return False
    if hit.scope_tag != filt.caller_scope_filter:
        return False
    if filt.chunk_kinds is not None and hit.chunk_kind not in filt.chunk_kinds:
        return False
    if filt.chunk_ids is not None:
        allowed = set(filt.chunk_ids)
        if hit.chunk_id not in allowed and hit.block_id not in allowed:
            return False
    if filt.block_ids is not None and hit.block_id not in filt.block_ids:
        return False
    if filt.doc_id is not None and hit.doc_id != filt.doc_id:
        return False
    if filt.doc_type is not None and hit.doc_type != filt.doc_type:
        return False
    if filt.polymer_family is not None and hit.polymer_family != filt.polymer_family:
        return False
    if filt.canonical_grade is not None and hit.canonical_grade != filt.canonical_grade:
        return False
    return filt.trust_level is None or hit.trust_level == filt.trust_level


class SpyIndex:
    """In-memory index that records filters and applies them."""

    def __init__(self, hits: list[SearchHit]) -> None:
        self.hits = list(hits)
        self.calls: list[dict[str, Any]] = []

    def hybrid_search(self, query_text: str, **kwargs: Any) -> list[SearchHit]:
        self.calls.append({"query_text": query_text, **kwargs})
        filt = kwargs.get("retrieval_filter")
        chosen = list(self.hits)
        if isinstance(filt, RetrievalFilter):
            chosen = [hit for hit in chosen if _hit_matches(hit, filt)]
        top_k = int(kwargs.get("top_k") or len(chosen) or 1)
        return chosen[:top_k]


class SpyEmbed:
    def __call__(self, texts: Sequence[str]) -> list[list[float]]:
        return [_unit() for _ in texts]


class SpyRerank:
    def __init__(self, score: float = 0.9) -> None:
        self.score = score

    def __call__(
        self,
        query: str,
        documents: Sequence[str],
        top_n: int | None,
    ) -> list[tuple[int, float]]:
        return [(index, self.score) for index in range(len(documents))]


def _service_over(index: SpyIndex, *, database_url: str | None) -> PolymerKBService:
    retriever = HybridRetriever(
        index,
        SpyEmbed(),
        rerank_fn=SpyRerank(0.91),
        database_url=database_url,
        conn=None,
    )
    return PolymerKBService(database_url=database_url, retriever=retriever)


def _tool(server: FastMCP, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    result = asyncio.run(server.call_tool(name, arguments))
    assert result.is_error is False, result.content
    payload = result.structured_content
    assert isinstance(payload, dict)
    assert "result" not in payload
    return payload


def _sample_gate(block_id: str) -> GatedQueryResult:
    conditions = ConditionEcho(condition_state="dry", condition_temp_c=23)
    fact = GatedPropertyFact(
        prop_id="offline-prop",
        doc_id="offline-doc",
        doc_revision="v1",
        block_id=block_id,
        grade_id="offline-grade",
        canonical_grade="s401-offline-grade",
        polymer_family="PA66",
        property_category="Mechanical",
        property_name_std="tensile_strength",
        value_role="typical",
        value_relation="exact",
        si_lower=180,
        si_lower_inclusive=True,
        si_upper=180,
        si_upper_inclusive=True,
        is_approximate=False,
        trust_level="model_extracted",
        review_status="auto_approved",
        scope_tag="public",
        match_certainty="strict_guaranteed",
        predicate_idx=0,
        conditions=conditions,
        citation=CellCitation(
            doc_id="offline-doc",
            block_id=block_id,
            evidence_quote="180",
        ),
    )
    bucket = ConditionBucketGroup(
        grade_id=fact.grade_id,
        canonical_grade=fact.canonical_grade,
        property_name_std=fact.property_name_std,
        value_role_bucket="typical_or_nominal",
        conditions=conditions,
        facts=[fact],
        multi_source_values=False,
    )
    return GatedQueryResult(
        abstained=False,
        abstention_reason=None,
        allow_cross_doc_join=False,
        cross_document_synthesis_warning=False,
        multi_source_values=False,
        multi_condition_bucket_warning=False,
        rows=[fact],
        allowed_block_ids=[block_id],
        buckets=[bucket],
    )


def _gate_must_not_run(*_args: Any, **_kwargs: Any) -> GatedQueryResult:
    raise AssertionError("gate must not run")


def _patched_sample_gate(*_args: Any, **_kwargs: Any) -> GatedQueryResult:
    return _sample_gate("block-1")


def _echo_query(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "grade": CANON_BASE,
        "predicates": [
            {
                "property_name_std": "tensile_strength",
                "comparator": "gte",
                "value_si": 100,
            }
        ],
    }
    payload.update(overrides)
    return payload


def _pair(api: _Api, payload: dict[str, Any]) -> list[dict[str, Any]]:
    response = api.client.post("/api/v1/query/properties", json=payload)
    assert response.status_code == 200, response.text
    return [response.json(), _tool(api.mcp, "query_structured_properties", payload)]


def _assert_echo_conditions(echo: dict[str, Any]) -> None:
    assert set(echo) == set(_CONDITION_KEYS)
    assert echo["condition_state"] == "dry"
    assert echo["condition_temp_c"] == 23
    assert echo["condition_humidity_pct"] == 50
    assert echo["specimen_code"] == "1A"
    assert echo["test_standard_family"] == "ISO 527"
    assert echo["test_standard_raw"] == "ISO 527-2/1A"
    assert echo["condition_load_mpa"] is None
    assert echo["condition_thickness_mm"] is None
    assert echo["condition_frequency_hz"] is None
    assert echo["condition_extra_json"] == {"note": "s401"}


def _assert_echo_payload(payload: dict[str, Any]) -> None:
    assert payload["abstained"] is False
    assert payload["abstention_reason"] is None
    assert payload["allow_cross_doc_join"] is False
    assert payload["cross_document_synthesis_warning"] is False
    assert payload["multi_source_values"] is True
    assert payload["multi_condition_bucket_warning"] is False
    assert payload["allowed_block_ids"] == [BLOCK_ECHO]
    assert len(payload["buckets"]) == 1
    bucket = payload["buckets"][0]
    assert bucket["multi_source_values"] is True
    assert len(bucket["facts"]) == 2
    _assert_echo_conditions(bucket["conditions"])
    assert {fact["prop_id"] for fact in payload["rows"]} == {PROP_180, PROP_190}
    assert {fact["si_lower"] for fact in payload["rows"]} == {180, 190}
    for fact in payload["rows"]:
        _assert_echo_conditions(fact["conditions"])
        citation = fact["citation"]
        assert set(citation) == set(_CITATION_KEYS)
        assert citation["doc_id"] == DOC_ECHO
        assert citation["block_id"] == BLOCK_ECHO
        assert citation["evidence_quote"] == fact["raw_value_str"]
        assert citation["evidence_page"] == 2
        assert citation["evidence_bbox"] == _BBOX
        assert citation["source_row_idx"] == 4
        assert citation["bound_col_header"] == "Tensile strength"
        assert citation["bound_footnote_markers"] == ["1)"]
        assert fact["trust_level"] == "model_extracted"
        assert fact["review_status"] == "auto_approved"
        assert fact["doc_revision"] == "rev-echo"
        assert fact["value_role"] == "typical"
        assert fact["match_certainty"] == "strict_guaranteed"
        assert fact["scope_tag"] == "public"
        assert fact["grade_id"] == GRADE_BASE
        assert fact["canonical_grade"] == CANON_BASE
    columns = {fact["raw_value_str"]: fact["citation"]["source_col_idx"] for fact in payload["rows"]}
    assert columns == {"180": 3, "190": 4}


def _real_doc_ids() -> tuple[str, ...]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT doc_id FROM raw_documents WHERE doc_id = ANY(%s) ORDER BY doc_id",
            (list(_REAL_DOCS),),
        ).fetchall()
    return tuple(str(row[0]) for row in rows)


def _purge_s401() -> None:
    statements = (
        """
        DELETE FROM review_queue
        WHERE doc_id LIKE 's401-%'
           OR COALESCE(prop_id, '') LIKE 's401-%'
           OR COALESCE(block_id, '') LIKE 's401-%'
        """,
        """
        DELETE FROM material_properties
        WHERE prop_id LIKE 's401-%'
           OR doc_id LIKE 's401-%'
           OR grade_id LIKE 's401-%'
           OR block_id LIKE 's401-%'
        """,
        """
        DELETE FROM milvus_sync_outbox
        WHERE doc_id LIKE 's401-%' OR chunk_id LIKE 's401-%'
        """,
        """
        DELETE FROM entity_relations
        WHERE COALESCE(doc_id, '') LIKE 's401-%'
           OR source_grade_id LIKE 's401-%'
           OR target_grade_id LIKE 's401-%'
        """,
        """
        DELETE FROM entity_aliases
        WHERE grade_id LIKE 's401-%'
           OR alias_text ILIKE 's401%'
           OR alias_normalized ILIKE 's401%'
        """,
        """
        DELETE FROM parsed_blocks
        WHERE block_id LIKE 's401-%' OR doc_id LIKE 's401-%'
        """,
        """
        DELETE FROM material_grades
        WHERE grade_id LIKE 's401-%' OR canonical_grade ILIKE 's401%'
        """,
        """
        DELETE FROM raw_documents
        WHERE doc_id LIKE 's401-%' OR revision_group_key LIKE 's401-%'
        """,
    )
    with connect() as conn:
        for statement in statements:
            conn.execute(statement)
        exists = conn.execute("SELECT to_regclass('public.pg_fallback_chunks')").fetchone()
        if exists is not None and exists[0] is not None:
            conn.execute(
                """
                DELETE FROM pg_fallback_chunks
                WHERE starts_with(doc_id, 's401-')
                   OR starts_with(chunk_id, 's401-')
                   OR starts_with(block_id, 's401-')
                """
            )


def _s401_residue() -> dict[str, int]:
    checks = {
        "docs": """
            SELECT COUNT(*) FROM raw_documents
            WHERE doc_id LIKE 's401-%' OR revision_group_key LIKE 's401-%'
        """,
        "blocks": """
            SELECT COUNT(*) FROM parsed_blocks
            WHERE doc_id LIKE 's401-%' OR block_id LIKE 's401-%'
        """,
        "props": """
            SELECT COUNT(*) FROM material_properties
            WHERE doc_id LIKE 's401-%' OR prop_id LIKE 's401-%'
               OR grade_id LIKE 's401-%' OR block_id LIKE 's401-%'
        """,
        "grades": """
            SELECT COUNT(*) FROM material_grades
            WHERE grade_id LIKE 's401-%' OR canonical_grade ILIKE 's401%'
        """,
        "aliases": """
            SELECT COUNT(*) FROM entity_aliases
            WHERE grade_id LIKE 's401-%'
               OR alias_text ILIKE 's401%'
               OR alias_normalized ILIKE 's401%'
        """,
        "relations": """
            SELECT COUNT(*) FROM entity_relations
            WHERE COALESCE(doc_id, '') LIKE 's401-%'
               OR source_grade_id LIKE 's401-%'
               OR target_grade_id LIKE 's401-%'
        """,
        "outbox": """
            SELECT COUNT(*) FROM milvus_sync_outbox
            WHERE doc_id LIKE 's401-%' OR chunk_id LIKE 's401-%'
        """,
        "queue": """
            SELECT COUNT(*) FROM review_queue
            WHERE doc_id LIKE 's401-%'
               OR COALESCE(prop_id, '') LIKE 's401-%'
               OR COALESCE(block_id, '') LIKE 's401-%'
        """,
    }
    leftover: dict[str, int] = {}
    with connect() as conn:
        for name, sql in checks.items():
            count = int(conn.execute(sql).fetchone()[0])
            if count:
                leftover[name] = count
    return leftover


def _insert_doc(
    conn: Any,
    doc_id: str,
    *,
    group: str,
    revision: str = "v1",
    latest: bool = True,
    scope: str = "public",
    family: str = "PA66",
    manufacturer: str = "s401-lab",
    doc_type: str = "TDS",
    file_name: str | None = None,
    source_url: str | None = None,
    fingerprint: str | None = None,
    created_at: datetime | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO raw_documents (
            doc_id, sha256, revision_group_key, doc_revision, is_latest_revision,
            doc_type, polymer_family, manufacturer, scope_tag, parser_fingerprint,
            parse_status, source_url, file_name, created_at
        ) VALUES (
            %(doc_id)s, %(sha256)s, %(group)s, %(revision)s, %(latest)s,
            %(doc_type)s, %(family)s, %(manufacturer)s, %(scope)s, %(fingerprint)s,
            'ready_for_index', %(source_url)s, %(file_name)s,
            COALESCE(%(created_at)s, NOW())
        )
        """,
        {
            "doc_id": doc_id,
            "sha256": _sha("doc:" + doc_id),
            "group": group,
            "revision": revision,
            "latest": latest,
            "doc_type": doc_type,
            "family": family,
            "manufacturer": manufacturer,
            "scope": scope,
            "fingerprint": fingerprint,
            "source_url": source_url,
            "file_name": file_name,
            "created_at": created_at,
        },
    )


def _insert_grade(
    conn: Any,
    grade_id: str,
    canonical: str,
    *,
    family: str = "PA66",
    manufacturer: str = "s401-lab",
    base: str | None = None,
    color: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO material_grades (
            grade_id, canonical_grade, polymer_family, manufacturer,
            base_grade_code, color_variant_code
        ) VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (grade_id, canonical, family, manufacturer, base, color),
    )


def _insert_block(
    conn: Any,
    block_id: str,
    doc_id: str,
    *,
    block_type: str,
    text: str,
    active: bool = True,
    page: int = 1,
    order: int = 0,
    footnote: str | None = None,
    footnote_ids: list[Any] | None = None,
    grid: dict[str, Any] | None = None,
    page_span: list[Any] | None = None,
    bbox: list[Any] | None = None,
    section: str = "Body",
) -> None:
    if block_type == "table" and grid is None:
        grid = {"has_valid_header": True, "header_row_count": 1, "cells": []}
    conn.execute(
        """
        INSERT INTO parsed_blocks (
            block_id, doc_id, parser_run_id, is_active_parse, page_no, page_span,
            reading_order_idx, block_type, section_path, bbox, content_text,
            table_grid_json, linked_footnote_ids, linked_footnote_text, content_hash
        ) VALUES (
            %(block_id)s, %(doc_id)s, 's401', %(active)s, %(page)s, %(page_span)s,
            %(order)s, %(block_type)s, %(section)s, %(bbox)s, %(text)s,
            %(grid)s, %(footnote_ids)s, %(footnote)s, %(content_hash)s
        )
        """,
        {
            "block_id": block_id,
            "doc_id": doc_id,
            "active": active,
            "page": page,
            "page_span": Jsonb(page_span or []),
            "order": order,
            "block_type": block_type,
            "section": section,
            "bbox": Jsonb(bbox or []),
            "text": text,
            "grid": None if grid is None else Jsonb(grid),
            "footnote_ids": Jsonb(footnote_ids or []),
            "footnote": footnote,
            "content_hash": _sha("block:" + block_id),
        },
    )


def _insert_prop(
    conn: Any,
    *,
    prop_id: str,
    doc_id: str,
    block_id: str,
    grade_id: str,
    property_name: str,
    si: float,
    review_status: str = "auto_approved",
    trust_level: str = "model_extracted",
    is_latest: bool = True,
    quote: str | None = None,
    column: int = 3,
    temp: float = 23,
    humidity: float = 50,
) -> None:
    category = "Mechanical" if property_name.startswith("tensile_") else "Thermal"
    conn.execute(
        """
        INSERT INTO material_properties (
            prop_id, doc_id, block_id, grade_id,
            property_category, property_name_std, property_name_raw,
            value_role, raw_value_str, raw_unit, value_relation,
            si_lower, si_lower_inclusive, si_upper, si_upper_inclusive,
            is_approximate, si_unit,
            test_standard_raw, test_standard_family, specimen_code,
            condition_state, condition_temp_c, condition_humidity_pct,
            condition_extra_json,
            source_row_idx, source_col_idx, bound_col_header, bound_footnote_markers,
            evidence_quote, evidence_page, evidence_bbox,
            trust_level, review_status, conflict_group_id, is_latest_revision
        ) VALUES (
            %(prop_id)s, %(doc_id)s, %(block_id)s, %(grade_id)s,
            %(category)s, %(property_name)s, %(property_name)s,
            'typical', %(raw)s, 'MPa', 'exact',
            %(si)s, TRUE, %(si)s, TRUE,
            FALSE, 'MPa',
            'ISO 527-2/1A', 'ISO 527', '1A',
            'dry', %(temp)s, %(humidity)s,
            %(extra)s,
            4, %(column)s, 'Tensile strength', %(markers)s,
            %(quote)s, 2, %(bbox)s,
            %(trust)s, %(review)s, NULL, %(latest)s
        )
        """,
        {
            "prop_id": prop_id,
            "doc_id": doc_id,
            "block_id": block_id,
            "grade_id": grade_id,
            "category": category,
            "property_name": property_name,
            "raw": str(int(si)) if si == int(si) else str(si),
            "si": si,
            "temp": temp,
            "humidity": humidity,
            "extra": Jsonb({"note": "s401"}),
            "column": column,
            "markers": Jsonb(["1)"]),
            "quote": str(int(si)) if quote is None and si == int(si) else (quote or str(si)),
            "bbox": Jsonb(_BBOX),
            "trust": trust_level,
            "review": review_status,
            "latest": is_latest,
        },
    )


def _seed_s401() -> None:
    with connect() as conn:
        _insert_grade(conn, GRADE_BASE, CANON_BASE, base="70G33L")
        _insert_grade(conn, GRADE_COLOR, CANON_COLOR, base="70G33L", color="NC010")
        _insert_grade(
            conn,
            GRADE_PC,
            CANON_PC,
            family="PC",
            manufacturer="s401-other",
        )
        _insert_grade(conn, GRADE_BUCKET, CANON_BUCKET)
        _insert_grade(conn, GRADE_CROSS, CANON_CROSS)
        _insert_grade(conn, GRADE_SAME, CANON_SAME)
        _insert_grade(conn, GRADE_HIDDEN, CANON_HIDDEN)
        _insert_grade(conn, GRADE_REV, CANON_REV)
        conn.execute(
            """
            INSERT INTO entity_aliases (
                grade_id, alias_text, alias_normalized, alias_type, approved
            ) VALUES (%s, %s, %s, 'grade_alias', TRUE)
            """,
            (GRADE_BASE, ALIAS_BASE, alias_key(ALIAS_BASE)),
        )
        conn.execute(
            """
            INSERT INTO entity_aliases (
                grade_id, alias_text, alias_normalized, alias_type, approved
            ) VALUES (%s, %s, %s, 'grade_alias', FALSE)
            """,
            (GRADE_BASE, ALIAS_UNAPPROVED, alias_key(ALIAS_UNAPPROVED)),
        )
        conn.execute(
            """
            INSERT INTO entity_relations (
                source_grade_id, target_grade_id, relation_type, doc_id, metadata_json
            ) VALUES (%s, %s, 'color_variant', NULL, %s)
            """,
            (GRADE_BASE, GRADE_COLOR, Jsonb({"note": "s401"})),
        )
        _insert_doc(
            conn,
            DOC_ECHO,
            group="s401-group-echo",
            revision="rev-echo",
            file_name="s401-echo.pdf",
            source_url="https://example.invalid/s401-echo.pdf",
            fingerprint="s401:abcd1234",
        )
        _insert_doc(conn, DOC_BUCKET, group="s401-group-bucket")
        _insert_doc(conn, DOC_CROSS_A, group="s401-group-cross-a")
        _insert_doc(conn, DOC_CROSS_B, group="s401-group-cross-b")
        _insert_doc(conn, DOC_SAME, group="s401-group-same")
        _insert_doc(
            conn,
            DOC_HIDDEN,
            group="s401-group-hidden",
            revision="rev-hidden",
            scope="internal",
        )
        _insert_doc(
            conn,
            DOC_REV_V1,
            group=GROUP_REV,
            revision="v1",
            latest=False,
            created_at=datetime(2020, 1, 1, tzinfo=UTC),
        )
        _insert_doc(
            conn,
            DOC_REV_V2,
            group=GROUP_REV,
            revision="v2",
            latest=True,
            created_at=datetime(2020, 2, 1, tzinfo=UTC),
        )
        _insert_doc(
            conn,
            DOC_REV_INTERNAL,
            group=GROUP_REV,
            revision="vint",
            latest=False,
            scope="internal",
            created_at=datetime(2020, 3, 1, tzinfo=UTC),
        )
        _insert_block(
            conn,
            BLOCK_ECHO,
            DOC_ECHO,
            block_type="table",
            text="s401-ECHO-TABLE tensile",
            page=2,
            footnote=FOOTNOTE,
            footnote_ids=["fn-1"],
            grid=_GRID,
            page_span=[2],
            bbox=_BBOX,
            section="Mechanical",
        )
        _insert_block(conn, BLOCK_BUCKET, DOC_BUCKET, block_type="text", text="s401 bucket")
        _insert_block(conn, BLOCK_CROSS_A, DOC_CROSS_A, block_type="text", text="s401 cross a")
        _insert_block(conn, BLOCK_CROSS_B, DOC_CROSS_B, block_type="text", text="s401 cross b")
        _insert_block(conn, BLOCK_SAME, DOC_SAME, block_type="text", text="s401 same")
        _insert_block(conn, BLOCK_HIDDEN, DOC_HIDDEN, block_type="text", text=SECRET)
        _insert_block(conn, BLOCK_REV_V1_A, DOC_REV_V1, block_type="text", text="s401 rev v1 a")
        _insert_block(
            conn,
            BLOCK_REV_V1_B,
            DOC_REV_V1,
            block_type="text",
            text="s401 rev v1 b",
            active=False,
            order=1,
        )
        _insert_block(conn, BLOCK_REV_V2, DOC_REV_V2, block_type="text", text="s401 rev v2")
        _insert_block(
            conn,
            BLOCK_REV_INTERNAL,
            DOC_REV_INTERNAL,
            block_type="text",
            text="s401 rev internal",
        )
        _insert_prop(
            conn,
            prop_id=PROP_180,
            doc_id=DOC_ECHO,
            block_id=BLOCK_ECHO,
            grade_id=GRADE_BASE,
            property_name="tensile_strength",
            si=180,
            column=3,
        )
        _insert_prop(
            conn,
            prop_id=PROP_190,
            doc_id=DOC_ECHO,
            block_id=BLOCK_ECHO,
            grade_id=GRADE_BASE,
            property_name="tensile_strength",
            si=190,
            column=4,
        )
        _insert_prop(
            conn,
            prop_id=PROP_PENDING,
            doc_id=DOC_ECHO,
            block_id=BLOCK_ECHO,
            grade_id=GRADE_BASE,
            property_name="tensile_strength",
            si=50,
            review_status="pending_review",
        )
        _insert_prop(
            conn,
            prop_id=PROP_REJECTED,
            doc_id=DOC_ECHO,
            block_id=BLOCK_ECHO,
            grade_id=GRADE_BASE,
            property_name="tensile_strength",
            si=40,
            review_status="rejected",
        )
        _insert_prop(
            conn,
            prop_id=PROP_BUCKET_23,
            doc_id=DOC_BUCKET,
            block_id=BLOCK_BUCKET,
            grade_id=GRADE_BUCKET,
            property_name="tensile_strength",
            si=100,
            temp=23,
        )
        _insert_prop(
            conn,
            prop_id=PROP_BUCKET_80,
            doc_id=DOC_BUCKET,
            block_id=BLOCK_BUCKET,
            grade_id=GRADE_BUCKET,
            property_name="tensile_strength",
            si=110,
            temp=80,
        )
        _insert_prop(
            conn,
            prop_id=PROP_CROSS_STR,
            doc_id=DOC_CROSS_A,
            block_id=BLOCK_CROSS_A,
            grade_id=GRADE_CROSS,
            property_name="tensile_strength",
            si=200,
        )
        _insert_prop(
            conn,
            prop_id=PROP_CROSS_MOD,
            doc_id=DOC_CROSS_B,
            block_id=BLOCK_CROSS_B,
            grade_id=GRADE_CROSS,
            property_name="tensile_modulus",
            si=9000,
        )
        _insert_prop(
            conn,
            prop_id=PROP_SAME_STR,
            doc_id=DOC_SAME,
            block_id=BLOCK_SAME,
            grade_id=GRADE_SAME,
            property_name="tensile_strength",
            si=210,
        )
        _insert_prop(
            conn,
            prop_id=PROP_SAME_MOD,
            doc_id=DOC_SAME,
            block_id=BLOCK_SAME,
            grade_id=GRADE_SAME,
            property_name="tensile_modulus",
            si=8000,
        )
        _insert_prop(
            conn,
            prop_id=PROP_HIDDEN,
            doc_id=DOC_HIDDEN,
            block_id=BLOCK_HIDDEN,
            grade_id=GRADE_HIDDEN,
            property_name="tensile_strength",
            si=300,
            quote=SECRET,
        )
        _insert_prop(
            conn,
            prop_id=PROP_REV_OLD,
            doc_id=DOC_REV_V1,
            block_id=BLOCK_REV_V1_A,
            grade_id=GRADE_REV,
            property_name="tensile_strength",
            si=100,
            review_status="superseded",
            is_latest=False,
        )
        _insert_prop(
            conn,
            prop_id=PROP_REV_NEW,
            doc_id=DOC_REV_V2,
            block_id=BLOCK_REV_V2,
            grade_id=GRADE_REV,
            property_name="tensile_strength",
            si=120,
        )


def _pg_hits() -> list[SearchHit]:
    card_id = property_card_chunk_id(GRADE_BASE, DOC_ECHO)
    return [
        _hit(
            chunk_id=BLOCK_ECHO,
            block_id=BLOCK_ECHO,
            doc_id=DOC_ECHO,
            block_type="table",
            body_text="s401-ECHO-TABLE tensile",
            searchable_text="s401-ECHO-TABLE tensile",
        ),
        _hit(
            chunk_id=BLOCK_DECOY,
            block_id=BLOCK_DECOY,
            doc_id="s401-doc-decoy",
            body_text="s401-DECOY-UNRELATED",
            searchable_text="s401-DECOY-UNRELATED",
        ),
        _hit(
            chunk_id=BLOCK_PAPER,
            block_id=BLOCK_PAPER,
            doc_id="s401-doc-paper",
            doc_type="PAPER",
            body_text="s401-PAPER-TEXT",
            searchable_text="s401-PAPER-TEXT",
        ),
        _hit(
            chunk_id=BLOCK_PC,
            block_id=BLOCK_PC,
            doc_id="s401-doc-pc",
            polymer_family="PC",
            body_text="s401-PC-ONLY",
            searchable_text="s401-PC-ONLY",
        ),
        _hit(
            chunk_id=BLOCK_HIDDEN,
            block_id=BLOCK_HIDDEN,
            doc_id=DOC_HIDDEN,
            scope_tag="internal",
            body_text=SECRET,
            searchable_text=SECRET,
        ),
        _hit(
            chunk_id=card_id,
            block_id="",
            doc_id=DOC_ECHO,
            chunk_kind="property_card",
            block_type="card",
            canonical_grade=CANON_BASE,
            trust_level="model_extracted",
            body_text="s401 card tensile_strength 180",
            searchable_text="s401 card tensile_strength 180",
        ),
    ]


@dataclass
class _Api:
    client: TestClient
    mcp: FastMCP
    index: SpyIndex


@pytest.fixture(scope="module")
def s401_api() -> Iterator[_Api]:
    before = _real_doc_ids()
    try:
        _purge_s401()
        assert _s401_residue() == {}
        _seed_s401()
        index = SpyIndex(_pg_hits())
        service = _service_over(index, database_url=get_settings().database_url)
        mcp = create_mcp_server(service)
        with TestClient(create_app(service)) as client:
            yield _Api(client, mcp, index)
    finally:
        _purge_s401()
        assert _s401_residue() == {}
        assert _real_doc_ids() == before


def _drop_s401(store: MilvusIndexStore) -> list[str]:
    if store.collection_name != _COLLECTION:
        raise RuntimeError(f"refusing to drop {store.collection_name}")
    if store.collection_name == _REAL_COLLECTION:
        raise RuntimeError("refusing to drop the production collection")
    if store.client.has_collection(_COLLECTION):
        store.client.drop_collection(_COLLECTION)
    return list(store.client.list_collections())


def _parsed_chunk(
    block_id: str,
    doc_id: str,
    text: str,
    *,
    block_type: str,
    doc_type: str,
    family: str,
    scope: str,
) -> Any:
    block = {
        "block_id": block_id,
        "block_type": block_type,
        "page_no": 2,
        "content_text": text,
        "section_path": "s401",
        "linked_footnote_text": FOOTNOTE if block_type == "table" else "",
        "bbox": [],
    }
    doc = {
        "doc_id": doc_id,
        "doc_type": doc_type,
        "polymer_family": family,
        "scope_tag": scope,
    }
    return replace(build_parsed_chunk(block, doc), dense_vector=_unit())


def _live_chunks() -> list[Any]:
    card = build_property_card_chunk(
        [
            {
                "property_name_std": "tensile_strength",
                "raw_value_str": "180",
                "raw_unit": "MPa",
                "value_relation": "exact",
                "si_lower": 180,
                "si_upper": 180,
                "si_unit": "MPa",
                "value_role": "typical",
                "review_status": "auto_approved",
                "trust_level": "model_extracted",
                "is_latest_revision": True,
                "conflict_group_id": None,
                "test_standard_raw": "ISO 527-2/1A",
                "test_standard_family": "ISO 527",
                "specimen_code": "1A",
                "condition_state": "dry",
                "condition_temp_c": 23,
                "condition_humidity_pct": 50,
                "evidence_page": 2,
            }
        ],
        grade_id=GRADE_BASE,
        doc_id=DOC_ECHO,
        canonical_grade=CANON_BASE,
        doc_type="TDS",
        polymer_family="PA66",
        scope_tag="public",
        manufacturer="s401-lab",
    )
    if card is None:
        raise RuntimeError("property card was not built")
    return [
        _parsed_chunk(
            BLOCK_ECHO,
            DOC_ECHO,
            f"s401-ECHO-TABLE {_MECH}",
            block_type="table",
            doc_type="TDS",
            family="PA66",
            scope="public",
        ),
        _parsed_chunk(
            BLOCK_PAPER,
            "s401-doc-paper",
            "s401-PAPER-TEXT",
            block_type="text",
            doc_type="PAPER",
            family="PA66",
            scope="public",
        ),
        _parsed_chunk(
            BLOCK_DECOY,
            "s401-doc-decoy",
            "s401-DECOY-UNRELATED",
            block_type="text",
            doc_type="TDS",
            family="PA66",
            scope="public",
        ),
        _parsed_chunk(
            BLOCK_PC,
            "s401-doc-pc",
            "s401-PC-ONLY",
            block_type="text",
            doc_type="TDS",
            family="PC",
            scope="public",
        ),
        _parsed_chunk(
            BLOCK_HIDDEN,
            DOC_HIDDEN,
            SECRET,
            block_type="text",
            doc_type="TDS",
            family="PA66",
            scope="internal",
        ),
        replace(card, dense_vector=_unit()),
    ]


@dataclass
class _Live:
    client: TestClient
    mcp: FastMCP
    store: MilvusIndexStore
    had_real_collection: bool


@pytest.fixture(scope="module")
def s401_live(s401_api: _Api) -> Iterator[_Live]:
    del s401_api
    before = _real_doc_ids()
    store = MilvusIndexStore(uri=get_settings().milvus_uri, collection_name=_COLLECTION)
    had_real_collection = store.client.has_collection(_REAL_COLLECTION)
    try:
        names = _drop_s401(store)
        assert _COLLECTION not in names
        assert (_REAL_COLLECTION in names) == had_real_collection
        store.ensure_ready()
        store.upsert_chunks(_live_chunks())
        store.flush()
        retriever = HybridRetriever(
            store,
            SpyEmbed(),
            rerank_fn=SpyRerank(0.91),
            database_url=get_settings().database_url,
            conn=None,
        )
        service = PolymerKBService(
            database_url=get_settings().database_url,
            retriever=retriever,
        )
        mcp = create_mcp_server(service)
        with TestClient(create_app(service)) as client:
            yield _Live(client, mcp, store, had_real_collection)
    finally:
        remaining: list[str] = []
        try:
            remaining = _drop_s401(store)
            assert store.client.has_collection(_REAL_COLLECTION) == had_real_collection
        finally:
            store.close()
        assert _COLLECTION not in remaining
        assert (_REAL_COLLECTION in remaining) == had_real_collection
        assert _real_doc_ids() == before


def test_import_does_not_open_database_or_milvus() -> None:
    code = """
import asyncio
import psycopg
import polymer_kb.sync.milvus_store as milvus_store

def boom(*args, **kwargs):
    raise RuntimeError("opened at import")

psycopg.connect = boom
milvus_store.MilvusClient = boom

from fastapi.testclient import TestClient
from polymer_kb.api.app import create_app
from polymer_kb.mcp.server import create_mcp_server

client = TestClient(create_app())
health = client.get("/healthz")
assert health.status_code == 200, health.text
assert health.json()["status"] == "ok"
tools = asyncio.run(create_mcp_server().list_tools())
assert len(tools) == 4
print("ok")
"""
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_health_and_property_contract_validation() -> None:
    client = TestClient(create_app())
    health = client.get("/healthz")
    assert health.status_code == 200
    assert health.json() == {"status": "ok", "service": "polymer-kb"}
    invalid_name = client.post(
        "/api/v1/query/properties",
        json={"predicates": [{"property_name_std": "not_a_property"}]},
    )
    assert invalid_name.status_code == 422
    invalid_between = client.post(
        "/api/v1/query/properties",
        json={
            "predicates": [
                {
                    "property_name_std": "tensile_strength",
                    "comparator": "between",
                    "value_si_min": 10,
                    "value_si_max": 1,
                }
            ]
        },
    )
    assert invalid_between.status_code == 422


def test_mcp_lists_exactly_four_tools() -> None:
    server = create_mcp_server()
    tools = asyncio.run(server.list_tools())
    assert sorted(tool.name for tool in tools) == list(_TOOL_NAMES)
    schema = next(tool for tool in tools if tool.name == "query_structured_properties")
    assert set(schema.parameters["properties"]) == set(_QUERY_FIELDS)
    with pytest.raises(ValidationError):
        asyncio.run(
            server.call_tool(
                "query_structured_properties",
                {"predicates": [{"property_name_std": "not_a_property"}]},
            )
        )
    with pytest.raises(ValidationError):
        asyncio.run(
            server.call_tool(
                "query_structured_properties",
                {
                    "predicates": [
                        {
                            "property_name_std": "tensile_strength",
                            "comparator": "between",
                            "value_si_min": 10,
                            "value_si_max": 1,
                        }
                    ]
                },
            )
        )


def test_routed_modes_and_literature_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    hits = [
        _hit(chunk_id="block-1", block_id="block-1", body_text="allowed body"),
        _hit(
            chunk_id="block-table",
            block_id="block-table",
            block_type="table",
            body_text="raw table 180",
        ),
        _hit(chunk_id="block-decoy", block_id="block-decoy", body_text="decoy"),
        _hit(
            chunk_id="block-paper",
            block_id="block-paper",
            doc_type="PAPER",
            body_text="paper only",
        ),
        _hit(
            chunk_id="block-pc",
            block_id="block-pc",
            polymer_family="PC",
            body_text="pc only",
        ),
        _hit(
            chunk_id="block-secret",
            block_id="block-secret",
            scope_tag="internal",
            body_text="internal secret",
        ),
        _hit(
            chunk_id="card-1",
            block_id="",
            chunk_kind="property_card",
            block_type="card",
            canonical_grade="GradeX",
            trust_level="model_extracted",
            body_text="verified card",
        ),
    ]
    index = SpyIndex(hits)
    service = _service_over(index, database_url=None)
    client = TestClient(create_app(service))
    monkeypatch.setattr("polymer_kb.query.retriever.execute_pg_gate", _patched_sample_gate)
    structured = {
        "grade": "s401-offline-grade",
        "predicates": [
            {
                "property_name_std": "tensile_strength",
                "comparator": "gte",
                "value_si": 150,
            }
        ],
    }
    mode_a = client.post(
        "/api/v1/query",
        json={
            "query": "拉伸强度 >= 150 MPa 的 PA66",
            "structured_query": structured,
            "top_k": 10,
        },
    )
    assert mode_a.status_code == 200, mode_a.text
    mode_a_body = mode_a.json()
    assert mode_a_body["route"]["mode"] == "A"
    assert mode_a_body["gated_structured_facts"]["rows"][0]["prop_id"] == "offline-prop"
    assert [item["block_id"] for item in mode_a_body["supplementary_context"]] == ["block-1"]
    assert mode_a_body["mechanism_context"] == []
    assert all("decoy" not in item["body_text"] for item in mode_a_body["supplementary_context"])

    index.calls.clear()
    paused = client.post(
        "/api/v1/query",
        json={
            "query": "拉伸强度 >= 150 MPa 的 PA66",
            "structured_query": structured,
            "fetch_mode_a_supplementary_context": False,
            "top_k": 10,
        },
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["supplementary_context"] == []
    assert paused.json()["gated_structured_facts"]["rows"]
    assert index.calls == []

    mode_c = client.post(
        "/api/v1/query",
        json={"query": _COMPOUND, "structured_query": structured, "top_k": 10},
    )
    assert mode_c.status_code == 200, mode_c.text
    mode_c_body = mode_c.json()
    assert mode_c_body["route"]["mode"] == "C"
    assert mode_c_body["gated_structured_facts"]["rows"][0]["block_id"] == "block-1"
    assert [item["block_id"] for item in mode_c_body["supplementary_context"]] == ["block-1"]
    roles = {item["evidence_role"] for item in mode_c_body["mechanism_context"]}
    assert "raw_table_context" in roles
    assert all(
        item["can_promote_numbers_as_verified_fact"] is False
        for item in mode_c_body["mechanism_context"]
        if item["evidence_role"] == "raw_table_context"
    )
    assert "block-table" not in {item["block_id"] for item in mode_c_body["supplementary_context"]}

    mode_b = client.post("/api/v1/query", json={"query": _MECH, "top_k": 10})
    assert mode_b.status_code == 200, mode_b.text
    mode_b_body = mode_b.json()
    assert mode_b_body["route"]["mode"] == "B"
    assert mode_b_body["gated_structured_facts"] is None
    assert mode_b_body["abstained"] is False
    table_hits = [
        item for item in mode_b_body["mechanism_context"] if item["evidence_role"] == "raw_table_context"
    ]
    assert table_hits
    assert all(item["can_promote_numbers_as_verified_fact"] is False for item in table_hits)
    assert all(SECRET not in item["body_text"] for item in mode_b_body["mechanism_context"])
    assert all("internal secret" not in item["body_text"] for item in mode_b_body["mechanism_context"])

    monkeypatch.setattr("polymer_kb.query.retriever.execute_pg_gate", _gate_must_not_run)
    index.calls.clear()
    failed = client.post("/api/v1/query", json={"query": _UNPARSEABLE, "top_k": 5})
    assert failed.status_code == 200, failed.text
    failed_body = failed.json()
    assert failed_body["abstained"] is True
    assert failed_body["abstention_reason"] == "structured_parse_failed"
    assert failed_body["gated_structured_facts"] is None
    assert failed_body["mechanism_context"] == []
    assert failed_body["supplementary_context"] == []
    assert index.calls == []

    index.calls.clear()
    ablation = client.post(
        "/api/v1/query",
        json={"query": _UNPARSEABLE, "experiment_id": "E1", "top_k": 5},
    )
    assert ablation.status_code == 200, ablation.text
    ablation_body = ablation.json()
    assert ablation_body["route"]["mode"] == "B"
    assert ablation_body["route"]["routing_enabled"] is False
    assert ablation_body["experiment_id"] == "E1"
    assert ablation_body["abstention_reason"] != "structured_parse_failed"
    assert index.calls
    assert index.calls[-1]["retrieval_filter"].chunk_kinds == ("parsed_chunk",)

    index.calls.clear()
    literature = client.post(
        "/api/v1/search/literature",
        json={
            "query": "s401 literature",
            "caller_scope_filter": "public",
            "polymer_family": "PA66",
            "doc_type": "PAPER",
            "grade": "GradeX",
            "include_property_cards": False,
            "top_k": 3,
        },
    )
    assert literature.status_code == 200, literature.text
    filt = index.calls[-1]["retrieval_filter"]
    assert filt.caller_scope_filter == "public"
    assert filt.polymer_family == "PA66"
    assert filt.doc_type == "PAPER"
    assert filt.canonical_grade == "GradeX"
    assert filt.chunk_kinds == ("parsed_chunk",)
    assert literature.json()["results"] == []

    cards = client.post(
        "/api/v1/search/literature",
        json={
            "query": "s401 literature",
            "grade": "GradeX",
            "experiment_id": "E1",
            "include_property_cards": True,
            "top_k": 5,
        },
    )
    assert cards.status_code == 200, cards.text
    card_filter = index.calls[-1]["retrieval_filter"]
    assert card_filter.chunk_kinds == ("parsed_chunk", "property_card")
    card_body = cards.json()
    assert card_body["abstained"] is False
    assert {item["evidence_role"] for item in card_body["results"]} == {"verified_property_card"}
    assert all(item["can_promote_numbers_as_verified_fact"] is True for item in card_body["results"])

    scoped = client.post(
        "/api/v1/search/literature",
        json={"query": "s401 literature", "caller_scope_filter": "internal", "top_k": 10},
    )
    assert scoped.status_code == 200, scoped.text
    assert [item["body_text"] for item in scoped.json()["results"]] == ["internal secret"]
    public = client.post(
        "/api/v1/search/literature",
        json={"query": "s401 literature", "include_property_cards": False, "top_k": 10},
    )
    assert public.status_code == 200, public.text
    public_bodies = [item["body_text"] for item in public.json()["results"]]
    assert "internal secret" not in public_bodies
    assert "verified card" not in public_bodies
    paper = client.post(
        "/api/v1/search/literature",
        json={"query": "s401 literature", "doc_type": "PAPER", "top_k": 10},
    )
    assert paper.status_code == 200, paper.text
    paper_rows = paper.json()["results"]
    assert paper_rows
    assert {item["doc_type"] for item in paper_rows} == {"PAPER"}
    assert {item["evidence_role"] for item in paper_rows} == {"literature_text"}
    assert all(item["can_promote_numbers_as_verified_fact"] is False for item in paper_rows)


def test_seeded_health(s401_api: _Api) -> None:
    health = s401_api.client.get("/healthz")
    assert health.status_code == 200
    assert health.json() == {"status": "ok", "service": "polymer-kb"}


def test_single_bucket_lists_every_close_source(s401_api: _Api) -> None:
    for payload in _pair(s401_api, _echo_query()):
        _assert_echo_payload(payload)


def test_unequal_condition_buckets_warn(s401_api: _Api) -> None:
    payload = {
        "grade": CANON_BUCKET,
        "predicates": [
            {
                "property_name_std": "tensile_strength",
                "comparator": "gte",
                "value_si": 50,
            }
        ],
    }
    for body in _pair(s401_api, payload):
        assert body["abstained"] is False
        assert body["multi_condition_bucket_warning"] is True
        assert body["multi_source_values"] is False
        assert len(body["buckets"]) == 2
        assert {bucket["conditions"]["condition_temp_c"] for bucket in body["buckets"]} == {23, 80}
        assert all(bucket["multi_source_values"] is False for bucket in body["buckets"])
        assert all(len(bucket["facts"]) == 1 for bucket in body["buckets"])
        assert {fact["si_lower"] for fact in body["rows"]} == {100, 110}


def test_cross_document_join_is_explicit(s401_api: _Api) -> None:
    predicates = [
        {"property_name_std": "tensile_strength", "comparator": "gte", "value_si": 100},
        {"property_name_std": "tensile_modulus", "comparator": "gte", "value_si": 1000},
    ]
    closed = {"grade": CANON_CROSS, "predicates": predicates}
    for body in _pair(s401_api, closed):
        assert body["abstained"] is True
        assert body["abstention_reason"] == "empty_intersection"
        assert body["allow_cross_doc_join"] is False
        assert body["cross_document_synthesis_warning"] is False
        assert body["rows"] == []
    opened = {**closed, "allow_cross_doc_join": True}
    for body in _pair(s401_api, opened):
        assert body["abstained"] is False
        assert body["cross_document_synthesis_warning"] is True
        assert {fact["doc_id"] for fact in body["rows"]} == {DOC_CROSS_A, DOC_CROSS_B}
    same = {"grade": CANON_SAME, "predicates": predicates}
    for body in _pair(s401_api, same):
        assert body["abstained"] is False
        assert body["allow_cross_doc_join"] is False
        assert body["cross_document_synthesis_warning"] is False
        assert {fact["doc_id"] for fact in body["rows"]} == {DOC_SAME}
        assert len(body["rows"]) == 2


def test_structured_query_scope_isolation(s401_api: _Api) -> None:
    payload = {
        "grade": CANON_HIDDEN,
        "predicates": [
            {
                "property_name_std": "tensile_strength",
                "comparator": "gte",
                "value_si": 100,
            }
        ],
    }
    for body in _pair(s401_api, payload):
        assert body["abstained"] is True
        assert body["cross_document_synthesis_warning"] is False
        assert SECRET not in str(body)
        assert PROP_HIDDEN not in str(body)
    internal = {**payload, "caller_scope_filter": "internal"}
    for body in _pair(s401_api, internal):
        assert body["abstained"] is False
        assert {fact["scope_tag"] for fact in body["rows"]} == {"internal"}
        assert {fact["doc_revision"] for fact in body["rows"]} == {"rev-hidden"}
        assert body["rows"][0]["citation"]["evidence_quote"] == SECRET


def test_entity_resolution_does_not_fold_prefixes_or_colors(s401_api: _Api) -> None:
    def resolve(query: str, **params: Any) -> dict[str, Any]:
        response = s401_api.client.get(
            "/api/v1/entities/resolve",
            params={"query": query, **params},
        )
        assert response.status_code == 200, response.text
        return response.json()

    exact = resolve(CANON_BASE)
    assert [item["grade_id"] for item in exact["matches"]] == [GRADE_BASE]
    assert exact["matches"][0]["match_kind"] == "exact_canonical"
    assert exact["matches"][0]["canonical_grade"] == CANON_BASE
    assert exact["matches"][0]["color_variant_code"] is None
    relation = exact["matches"][0]["relations"][0]
    assert relation["source_grade_id"] == GRADE_BASE
    assert relation["target_grade_id"] == GRADE_COLOR
    assert relation["relation_type"] == "color_variant"
    assert relation["metadata_json"] == {"note": "s401"}
    assert relation["doc_id"] is None

    folded = resolve("S401-ZYTEL 70G33L")
    assert [item["grade_id"] for item in folded["matches"]] == [GRADE_BASE]
    assert folded["matches"][0]["match_kind"] == "exact_canonical"

    alias = resolve(ALIAS_BASE)
    assert [item["grade_id"] for item in alias["matches"]] == [GRADE_BASE]
    assert alias["matches"][0]["match_kind"] == "approved_alias"
    assert alias["matches"][0]["matched_text"] == ALIAS_BASE

    tokens = resolve("70G33L s401-Zytel")
    assert [item["grade_id"] for item in tokens["matches"]] == [GRADE_BASE]
    assert tokens["matches"][0]["match_kind"] == "exact_token"
    assert tokens["matches"][0]["matched_text"] == "70G33L s401-Zytel"

    color = resolve(CANON_COLOR)
    assert [item["grade_id"] for item in color["matches"]] == [GRADE_COLOR]
    assert color["matches"][0]["match_kind"] == "exact_canonical"
    assert color["matches"][0]["color_variant_code"] == "NC010"

    for query in ("70G33", "s401-Zytel 70G33"):
        missed = {item["grade_id"] for item in resolve(query)["matches"]}
        assert GRADE_BASE not in missed
        assert GRADE_COLOR not in missed

    unapproved = {item["grade_id"] for item in resolve(ALIAS_UNAPPROVED)["matches"]}
    assert GRADE_BASE not in unapproved
    assert resolve(CANON_BASE, polymer_family="PC")["matches"] == []
    assert resolve(CANON_BASE, manufacturer="s401-other")["matches"] == []
    assert resolve("   ")["matches"] == []

    mcp_exact = _tool(s401_api.mcp, "resolve_material_entity", {"query": CANON_BASE})
    assert [item["grade_id"] for item in mcp_exact["matches"]] == [GRADE_BASE]
    assert mcp_exact["matches"][0]["match_kind"] == "exact_canonical"
    mcp_token = _tool(
        s401_api.mcp,
        "resolve_material_entity",
        {"query": "70G33L s401-Zytel"},
    )
    assert [item["grade_id"] for item in mcp_token["matches"]] == [GRADE_BASE]
    assert mcp_token["matches"][0]["match_kind"] == "exact_token"


def _assert_audit(payload: dict[str, Any], *, prop_id: str, review: str, latest: bool, revision: str) -> None:
    assert payload["found"] is True
    assert payload["property_fact"] is None
    audit = payload["property_audit"]
    assert set(audit) == set(_AUDIT_KEYS)
    assert audit["prop_id"] == prop_id
    assert audit["review_status"] == review
    assert audit["trust_level"] == "model_extracted"
    assert audit["conflict_group_id"] is None
    assert audit["is_latest_revision"] is latest
    assert audit["doc_revision"] == revision
    assert audit["value_role"] == "typical"


def test_evidence_source_fact_audit_and_scope(s401_api: _Api) -> None:
    found = s401_api.client.get(
        f"/api/v1/evidence/{BLOCK_ECHO}",
        params={"prop_id": PROP_180},
    )
    assert found.status_code == 200, found.text
    body = found.json()
    assert body["found"] is True
    assert body["doc_id"] == DOC_ECHO
    assert body["doc_revision"] == "rev-echo"
    assert body["is_latest_revision"] is True
    assert body["file_name"] == "s401-echo.pdf"
    assert body["source_url"] == "https://example.invalid/s401-echo.pdf"
    assert body["parser_fingerprint"] == "s401:abcd1234"
    assert body["parse_status"] == "ready_for_index"
    assert body["page_no"] == 2
    assert body["page_span"] == [2]
    assert body["block_type"] == "table"
    assert body["content_text"] == "s401-ECHO-TABLE tensile"
    assert body["linked_footnote_ids"] == ["fn-1"]
    assert body["linked_footnote_text"] == FOOTNOTE
    assert body["table_grid_json"] == _GRID
    assert body["bbox"] == _BBOX
    assert body["scope_tag"] == "public"
    fact = body["property_fact"]
    assert fact["prop_id"] == PROP_180
    assert fact["match_certainty"] == "strict_guaranteed"
    assert fact["predicate_idx"] == 0
    assert fact["review_status"] == "auto_approved"
    _assert_echo_conditions(fact["conditions"])
    assert fact["citation"]["evidence_quote"] == "180"
    assert fact["citation"]["source_col_idx"] == 3
    assert body["property_audit"] is None

    mcp_fact = _tool(
        s401_api.mcp,
        "get_evidence_source",
        {"block_id": BLOCK_ECHO, "prop_id": PROP_180},
    )
    assert mcp_fact["linked_footnote_text"] == FOOTNOTE
    assert mcp_fact["property_fact"]["match_certainty"] == "strict_guaranteed"
    assert mcp_fact["property_fact"]["predicate_idx"] == 0
    assert mcp_fact["table_grid_json"] == _GRID

    plain = s401_api.client.get(f"/api/v1/evidence/{BLOCK_ECHO}")
    assert plain.status_code == 200, plain.text
    assert plain.json()["property_fact"] is None
    assert plain.json()["property_audit"] is None
    assert plain.json()["found"] is True

    pending = s401_api.client.get(
        f"/api/v1/evidence/{BLOCK_ECHO}",
        params={"prop_id": PROP_PENDING},
    )
    assert pending.status_code == 200, pending.text
    _assert_audit(
        pending.json(),
        prop_id=PROP_PENDING,
        review="pending_review",
        latest=True,
        revision="rev-echo",
    )
    rejected = _tool(
        s401_api.mcp,
        "get_evidence_source",
        {"block_id": BLOCK_ECHO, "prop_id": PROP_REJECTED},
    )
    _assert_audit(
        rejected,
        prop_id=PROP_REJECTED,
        review="rejected",
        latest=True,
        revision="rev-echo",
    )
    superseded = s401_api.client.get(
        f"/api/v1/evidence/{BLOCK_REV_V1_A}",
        params={"prop_id": PROP_REV_OLD},
    )
    assert superseded.status_code == 200, superseded.text
    _assert_audit(
        superseded.json(),
        prop_id=PROP_REV_OLD,
        review="superseded",
        latest=False,
        revision="v1",
    )
    missing_prop = s401_api.client.get(
        f"/api/v1/evidence/{BLOCK_ECHO}",
        params={"prop_id": "s401-prop-missing"},
    )
    assert missing_prop.status_code == 200, missing_prop.text
    assert missing_prop.json()["property_fact"] is None
    assert missing_prop.json()["property_audit"] is None

    hidden = s401_api.client.get(f"/api/v1/evidence/{BLOCK_HIDDEN}")
    assert hidden.status_code == 404
    assert hidden.json()["found"] is False
    assert hidden.json()["reason"] == "not_found_or_out_of_scope"
    assert hidden.json()["block_id"] == BLOCK_HIDDEN
    assert SECRET not in hidden.text
    mcp_hidden = _tool(s401_api.mcp, "get_evidence_source", {"block_id": BLOCK_HIDDEN})
    assert mcp_hidden["found"] is False
    assert mcp_hidden["reason"] == "not_found_or_out_of_scope"
    assert SECRET not in str(mcp_hidden)
    opened = s401_api.client.get(
        f"/api/v1/evidence/{BLOCK_HIDDEN}",
        params={"caller_scope_filter": "internal"},
    )
    assert opened.status_code == 200, opened.text
    assert opened.json()["scope_tag"] == "internal"
    assert opened.json()["content_text"] == SECRET

    latest = s401_api.client.get(
        f"/api/v1/evidence/{BLOCK_REV_V2}",
        params={"prop_id": PROP_REV_NEW},
    )
    assert latest.status_code == 200, latest.text
    assert latest.json()["property_fact"]["review_status"] == "auto_approved"
    assert latest.json()["property_fact"]["doc_revision"] == "v2"
    assert latest.json()["property_audit"] is None


def test_document_revisions_keep_scope(s401_api: _Api) -> None:
    listed = s401_api.client.get(f"/api/v1/documents/{DOC_REV_V2}/revisions")
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["requested_doc_id"] == DOC_REV_V2
    assert body["revision_group_key"] == GROUP_REV
    assert body["latest_doc_id"] == DOC_REV_V2
    assert body["total_revisions"] == 2
    assert [item["doc_id"] for item in body["revisions"]] == [DOC_REV_V1, DOC_REV_V2]
    old, new = body["revisions"]
    assert old["doc_revision"] == "v1"
    assert old["is_latest_revision"] is False
    assert old["active_block_count"] == 1
    assert old["total_block_count"] == 2
    assert old["property_status_counts"] == {"superseded": 1}
    assert old["scope_tag"] == "public"
    assert old["sha256"] == _sha("doc:" + DOC_REV_V1)
    assert new["doc_revision"] == "v2"
    assert new["is_latest_revision"] is True
    assert new["active_block_count"] == 1
    assert new["total_block_count"] == 1
    assert new["property_status_counts"] == {"auto_approved": 1}
    assert new["scope_tag"] == "public"
    assert DOC_REV_INTERNAL not in str(body)

    via_old = s401_api.client.get(f"/api/v1/documents/{DOC_REV_V1}/revisions")
    assert via_old.status_code == 200, via_old.text
    assert via_old.json()["requested_doc_id"] == DOC_REV_V1
    assert [item["doc_id"] for item in via_old.json()["revisions"]] == [DOC_REV_V1, DOC_REV_V2]

    hidden = s401_api.client.get(f"/api/v1/documents/{DOC_REV_INTERNAL}/revisions")
    assert hidden.status_code == 404
    assert hidden.json() == {"detail": "not_found_or_out_of_scope"}
    other_scope = s401_api.client.get(
        f"/api/v1/documents/{DOC_REV_V2}/revisions",
        params={"caller_scope_filter": "internal"},
    )
    assert other_scope.status_code == 404
    internal = s401_api.client.get(
        f"/api/v1/documents/{DOC_REV_INTERNAL}/revisions",
        params={"caller_scope_filter": "internal"},
    )
    assert internal.status_code == 200, internal.text
    internal_body = internal.json()
    assert internal_body["latest_doc_id"] is None
    assert internal_body["total_revisions"] == 1
    assert [item["doc_id"] for item in internal_body["revisions"]] == [DOC_REV_INTERNAL]
    assert internal_body["revisions"][0]["scope_tag"] == "internal"
    assert internal_body["revisions"][0]["is_latest_revision"] is False
    assert DOC_REV_V1 not in str(internal_body)
    assert DOC_REV_V2 not in str(internal_body)


def test_routed_query_uses_real_gate_and_spy_index(s401_api: _Api) -> None:
    s401_api.index.calls.clear()
    mode_a = s401_api.client.post(
        "/api/v1/query",
        json={
            "query": "拉伸强度 >= 150 MPa 的 PA66",
            "structured_query": _echo_query(),
            "top_k": 10,
        },
    )
    assert mode_a.status_code == 200, mode_a.text
    body = mode_a.json()
    assert body["route"]["mode"] == "A"
    _assert_echo_payload(body["gated_structured_facts"])
    assert [item["block_id"] for item in body["supplementary_context"]] == [BLOCK_ECHO]
    assert all("DECOY" not in item["body_text"] for item in body["supplementary_context"])
    assert body["mechanism_context"] == []

    mode_b = s401_api.client.post("/api/v1/query", json={"query": _MECH, "top_k": 10})
    assert mode_b.status_code == 200, mode_b.text
    routed = mode_b.json()
    assert routed["route"]["mode"] == "B"
    assert routed["gated_structured_facts"] is None
    tables = [
        item for item in routed["mechanism_context"] if item["evidence_role"] == "raw_table_context"
    ]
    assert tables
    assert all(item["can_promote_numbers_as_verified_fact"] is False for item in tables)
    assert all(SECRET not in item["body_text"] for item in routed["mechanism_context"])

    s401_api.index.calls.clear()
    literature = s401_api.client.post(
        "/api/v1/search/literature",
        json={
            "query": "s401",
            "grade": CANON_BASE,
            "include_property_cards": True,
            "top_k": 10,
        },
    )
    assert literature.status_code == 200, literature.text
    assert s401_api.index.calls[-1]["retrieval_filter"].canonical_grade == CANON_BASE
    rows = literature.json()["results"]
    assert rows
    assert {item["evidence_role"] for item in rows} == {"verified_property_card"}
    assert all(item["can_promote_numbers_as_verified_fact"] is True for item in rows)
    mcp_rows = _tool(
        s401_api.mcp,
        "search_literature_evidence",
        {
            "query": "s401",
            "polymer_family": "PA66",
            "doc_type": "PAPER",
            "include_property_cards": False,
            "top_k": 10,
        },
    )
    assert mcp_rows["results"]
    assert {item["doc_type"] for item in mcp_rows["results"]} == {"PAPER"}
    assert {item["evidence_role"] for item in mcp_rows["results"]} == {"literature_text"}
    assert all(item["can_promote_numbers_as_verified_fact"] is False for item in mcp_rows["results"])
    assert all(SECRET not in item["body_text"] for item in mcp_rows["results"])


def test_live_milvus_fastapi_and_mcp(s401_live: _Live) -> None:
    store = s401_live.store
    assert store.collection_name == _COLLECTION
    assert store.client.has_collection(_REAL_COLLECTION) == s401_live.had_real_collection
    control = store.hybrid_search(
        "s401",
        query_vector=_unit(),
        retrieval_filter=RetrievalFilter(is_searchable=True, caller_scope_filter="public"),
        top_k=10,
        use_dense=True,
        use_bm25=False,
        use_exact=False,
    )
    bodies = {hit.body_text for hit in control}
    assert any("s401-ECHO-TABLE" in text for text in bodies)
    assert any("s401-PAPER-TEXT" in text for text in bodies)
    assert any("s401-DECOY-UNRELATED" in text for text in bodies)
    assert any("s401-PC-ONLY" in text for text in bodies)
    assert any("tensile_strength" in text for text in bodies)
    assert all(SECRET not in text for text in bodies)
    assert all(hit.scope_tag == "public" for hit in control)

    public = s401_live.client.post(
        "/api/v1/search/literature",
        json={"query": "s401", "top_k": 10},
    )
    assert public.status_code == 200, public.text
    public_rows = public.json()["results"]
    public_text = " ".join(item["body_text"] for item in public_rows)
    assert "s401-ECHO-TABLE" in public_text
    assert "s401-PC-ONLY" in public_text
    assert SECRET not in public_text
    tables = [item for item in public_rows if item["evidence_role"] == "raw_table_context"]
    cards = [item for item in public_rows if item["evidence_role"] == "verified_property_card"]
    assert tables
    assert cards
    assert all(item["can_promote_numbers_as_verified_fact"] is False for item in tables)
    assert all(item["can_promote_numbers_as_verified_fact"] is True for item in cards)

    family = s401_live.client.post(
        "/api/v1/search/literature",
        json={"query": "s401", "polymer_family": "PA66", "top_k": 10},
    )
    assert family.status_code == 200, family.text
    assert all("s401-PC-ONLY" not in item["body_text"] for item in family.json()["results"])
    paper = s401_live.client.post(
        "/api/v1/search/literature",
        json={"query": "s401", "doc_type": "PAPER", "top_k": 10},
    )
    assert paper.status_code == 200, paper.text
    assert paper.json()["results"]
    assert {item["doc_type"] for item in paper.json()["results"]} == {"PAPER"}
    grade = s401_live.client.post(
        "/api/v1/search/literature",
        json={"query": "s401", "grade": CANON_BASE, "top_k": 10},
    )
    assert grade.status_code == 200, grade.text
    assert grade.json()["results"]
    assert {item["canonical_grade"] for item in grade.json()["results"]} == {CANON_BASE}
    assert {item["evidence_role"] for item in grade.json()["results"]} == {"verified_property_card"}

    mode_a = s401_live.client.post(
        "/api/v1/query",
        json={
            "query": "拉伸强度 >= 150 MPa 的 PA66",
            "structured_query": _echo_query(),
            "top_k": 10,
        },
    )
    assert mode_a.status_code == 200, mode_a.text
    routed = mode_a.json()
    assert routed["route"]["mode"] == "A"
    _assert_echo_payload(routed["gated_structured_facts"])
    assert routed["supplementary_context"]
    assert {item["block_id"] for item in routed["supplementary_context"]} == {BLOCK_ECHO}
    assert all("DECOY" not in item["body_text"] for item in routed["supplementary_context"])
    assert routed["mechanism_context"] == []

    mode_b = s401_live.client.post("/api/v1/query", json={"query": _MECH, "top_k": 10})
    assert mode_b.status_code == 200, mode_b.text
    mechanism = mode_b.json()
    assert mechanism["route"]["mode"] == "B"
    assert mechanism["gated_structured_facts"] is None
    live_tables = [
        item
        for item in mechanism["mechanism_context"]
        if item["evidence_role"] == "raw_table_context"
    ]
    assert live_tables
    assert all(item["can_promote_numbers_as_verified_fact"] is False for item in live_tables)
    assert all(SECRET not in item["body_text"] for item in mechanism["mechanism_context"])

    mcp_literature = _tool(
        s401_live.mcp,
        "search_literature_evidence",
        {"query": "s401", "caller_scope_filter": "public", "top_k": 10},
    )
    assert all(SECRET not in item["body_text"] for item in mcp_literature["results"])
    mcp_entity = _tool(s401_live.mcp, "resolve_material_entity", {"query": CANON_BASE})
    assert [item["grade_id"] for item in mcp_entity["matches"]] == [GRADE_BASE]
    mcp_query = _tool(s401_live.mcp, "query_structured_properties", _echo_query())
    _assert_echo_payload(mcp_query)
    mcp_evidence = _tool(
        s401_live.mcp,
        "get_evidence_source",
        {"block_id": BLOCK_ECHO, "prop_id": PROP_180},
    )
    assert mcp_evidence["linked_footnote_text"] == FOOTNOTE
    assert mcp_evidence["property_fact"]["citation"]["evidence_quote"] == "180"
    mcp_hidden = _tool(s401_live.mcp, "get_evidence_source", {"block_id": BLOCK_HIDDEN})
    assert mcp_hidden["found"] is False
    assert SECRET not in str(mcp_hidden)
