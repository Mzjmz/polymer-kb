"""Stage 4.2 live PostgreSQL 16 + Milvus 2.5.4 end-to-end suite (PRD §6.2).

MinerU payloads and the DashScope extractor are offline fixtures. PostgreSQL,
Milvus, the outbox worker, reconcile, the review CLI, hybrid retrieval,
FastAPI, and FastMCP are the real implementations.

Tests are ordered. Later tests continue from rows committed by earlier ones:

1. schema checks
2. TDS v1 + academic paper ingest
3. outbox drain and reconcile
4. Mode A / B / C retrieval against v1
5. review CLI on separate ``e2e-`` documents
6. TDS v2 supersession and paper re-parse
7. FastAPI and FastMCP against v2
8. AWR static scan and offline subprocess

The module fixture purges every ``e2e-`` row and drops only ``e2e_test_chunks``.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from psycopg.errors import CheckViolation
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from polymer_kb.api.app import create_app
from polymer_kb.api.service import PolymerKBService
from polymer_kb.config import get_settings
from polymer_kb.db.connection import connect
from polymer_kb.db.migrate import apply_migrations
from polymer_kb.ingestion.conflicts import (
    enqueue_property_card_outbox,
    persist_verified_properties,
    property_card_chunk_id,
)
from polymer_kb.ingestion.pipeline import DocumentMetadata, ingest_mineru_payload
from polymer_kb.ingestion.review_cli import main as review_main
from polymer_kb.ingestion.verifier import VerifiedPropertyDraft
from polymer_kb.mcp.server import create_mcp_server
from polymer_kb.query.retriever import HybridRetriever, RetrievalConfig
from polymer_kb.query.router import parse_structured_query
from polymer_kb.sync.milvus_store import MilvusIndexStore
from polymer_kb.sync.reconcile import check_reconcile
from polymer_kb.sync.worker import MilvusSyncWorker
from tests._pg_test_target import non_frozen_test_database_url

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "e2e-%"
COLLECTION = "e2e_test_chunks"
REAL_COLLECTION = "polymer_knowledge_chunks"
REAL_PAPERS = ("doc_366c0edd881c", "doc_44f9075302d6")
PAGE = [600, 800]
PRIMARY = "e2e-Zytel 70G33L"
COMPARE = "e2e-Zytel 70G30HSL"
TDS_V1 = "e2e-tds-v1"
TDS_V2 = "e2e-tds-v2"
PAPER = "e2e-paper-v1"
TDS_GROUP = "e2e-rev-group-tds"
PAPER_GROUP = "e2e-rev-group-paper"
FOOTNOTE_DRY = "1) Dry as molded, 23 °C, 50% RH, ISO 527"
FOOTNOTE_HDT_18 = "2) 1.8 MPa, ISO 75"
FOOTNOTE_HDT_045 = "3) 0.45 MPa, ISO 75"
PAPER_FOOTNOTE = "1) Unverified laboratory note, not a released TDS value."
STABLE_PROSE = (
    "玻璃纤维增强PA66时，拉伸模量上升，缺口冲击强度下降。"
    "纤维约束基体变形并改变能量耗散路径。"
)
REMOVED_PROSE = "试样制备与成型工艺见实验部分，不包含定量物性。"
NEW_PROSE = "再解析新增段落：界面黏结决定应力传递效率。"
DECOY_PROSE = "本页为目录与商标说明，不含测量数据。"
CAPTION = "e2e TDS mechanical grid"
PADDING = "PADDING " * 400
MODE_A_QUERY = f"{PRIMARY} tensile strength >= 150 MPa AND hdt > 220 °C"
MODE_B_QUERY = "为什么玻纤会提高拉伸模量、降低冲击强度？"
MODE_C_QUERY = (
    f"{PRIMARY} tensile strength >= 150 MPa，并解释为什么玻纤会提高拉伸模量、降低冲击强度？"
)
UNPARSEABLE = "筛选满足 >= 150 MPa 的未知玄学指标牌号"
# 200 vs 180 is exactly 10% under the max-denominator rule, so it is not a
# conflict. 220 and 260 are far enough from 180 and from each other.
EXPERT_MPA = 180.0
SURVIVOR_MPA = 220.0
DROPPED_MPA = 260.0
EXPERT_DOC = "e2e-review-expert"
SCAN_DOC = "e2e-review-scan"
LAST_DOC = "e2e-review-last"
EXPERT_GRADE = "e2e-grade-expert"
SCAN_GRADE = "e2e-grade-scan"
LAST_GRADE = "e2e-grade-last"
EXPERT_CANON = "e2e-ExpertGrade"
SCAN_CANON = "e2e-ScanGrade"
LAST_CANON = "e2e-LastGrade"
MCP_TOOLS = {
    "resolve_material_entity",
    "query_structured_properties",
    "search_literature_evidence",
    "get_evidence_source",
}

_RULES: dict[str, dict[str, Any]] = {
    "185": {
        "property_name_std": "tensile_strength",
        "raw_unit": "MPa",
        "condition_state": "dry",
        "condition_temp_c": 23,
        "condition_humidity_pct": 50,
        "test_standard_raw": "ISO 527",
    },
    "190": {
        "property_name_std": "tensile_strength",
        "raw_unit": "MPa",
        "condition_state": "dry",
        "condition_temp_c": 23,
        "condition_humidity_pct": 50,
        "test_standard_raw": "ISO 527",
    },
    "196": {
        "property_name_std": "tensile_strength",
        "raw_unit": "MPa",
        "condition_state": "dry",
        "condition_temp_c": 23,
        "condition_humidity_pct": 50,
        "test_standard_raw": "ISO 527",
    },
    "198": {
        "property_name_std": "tensile_strength",
        "raw_unit": "MPa",
        "condition_state": "dry",
        "condition_temp_c": 23,
        "condition_humidity_pct": 50,
        "test_standard_raw": "ISO 527",
    },
    "175": {"property_name_std": "tensile_strength", "raw_unit": "MPa"},
    "250": {
        "property_name_std": "hdt",
        "raw_unit": "°C",
        "condition_load_mpa": 1.8,
        "test_standard_raw": "ISO 75",
    },
    "210": {
        "property_name_std": "hdt",
        "raw_unit": "°C",
        "condition_load_mpa": 0.45,
        "test_standard_raw": "ISO 75",
    },
    "180 ± 5": {"property_name_std": "tensile_strength", "raw_unit": "MPa"},
}


class ScriptedDashScope:
    """Replay table candidates locally. The transport never opens a socket."""

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user = json.loads(body["messages"][1]["content"])
        blob = json.dumps(user, ensure_ascii=False)
        if "HEADERLESS-UNMERGED" in blob:
            raise AssertionError("headerless table was sent to DashScope")
        content = json.dumps({"candidates": _candidates_for(user)}, ensure_ascii=False)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": content}}]},
        )

    def client(self, cache_dir: Path) -> Any:
        from polymer_kb.clients.dashscope import DashScopeClient

        cache_dir.mkdir(parents=True, exist_ok=True)
        return DashScopeClient(
            cache_dir,
            api_key="e2e-offline-key",
            transport=httpx.MockTransport(self.handler),
        )


class RecordingReranker:
    """Score every hit high enough to pass ``min_relevance_score``."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []

    def __call__(
        self,
        query: str,
        documents: list[str],
        top_n: int | None,
    ) -> list[tuple[int, float]]:
        self.calls.append((query, list(documents)))
        return [(index, 0.95) for index in range(len(documents))]


class CountingStore:
    """Count ``hybrid_search`` calls and forward every other method."""

    def __init__(self, inner: MilvusIndexStore) -> None:
        self.inner = inner
        self.searches = 0

    def hybrid_search(self, *args: Any, **kwargs: Any) -> Any:
        self.searches += 1
        return self.inner.hybrid_search(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


def _unit_embed(texts: list[str] | tuple[str, ...]) -> list[list[float]]:
    return [[1.0, *([0.0] * 1023)] for _ in texts]


@dataclass
class World:
    url: str
    store: CountingStore
    embed: Any
    reranker: RecordingReranker
    retriever: HybridRetriever
    tmp: Path
    before_docs: set[str]
    before_papers: dict[str, bool]
    before_collection: bool
    stage: dict[str, Any] = field(default_factory=dict)


@pytest.fixture(scope="module")
def world() -> Any:
    settings = get_settings()
    url = non_frozen_test_database_url()
    apply_migrations(url)
    store: MilvusIndexStore | None = None
    before_docs: set[str] = set()
    before_papers = {doc_id: False for doc_id in REAL_PAPERS}
    before_collection = False
    try:
        with connect(url) as conn:
            _purge(conn)
            conn.commit()
            before_docs = _non_e2e_docs(conn)
            before_papers = {doc_id: doc_id in before_docs for doc_id in REAL_PAPERS}
        store = MilvusIndexStore(settings.milvus_uri, COLLECTION)
        before_collection = store.client.has_collection(REAL_COLLECTION)
        if store.client.has_collection(COLLECTION):
            store.client.drop_collection(COLLECTION)
        store.ensure_ready()
        counting = CountingStore(store)
        reranker = RecordingReranker()
        retriever = HybridRetriever(
            counting,
            _unit_embed,
            rerank_fn=reranker,
            database_url=url,
            config=RetrievalConfig(top_k=20, recall_k=30),
        )
        with tempfile.TemporaryDirectory(prefix="e2e-cache-") as cache:
            holder = World(
                url=url,
                store=counting,
                embed=_unit_embed,
                reranker=reranker,
                retriever=retriever,
                tmp=Path(cache),
                before_docs=before_docs,
                before_papers=before_papers,
                before_collection=before_collection,
            )
            yield holder
    finally:
        with connect(url) as conn:
            _purge(conn)
            conn.commit()
            leftover = _residue(conn)
            after_docs = _non_e2e_docs(conn)
            after_papers = {doc_id: doc_id in after_docs for doc_id in REAL_PAPERS}
        if store is not None:
            try:
                if store.client.has_collection(COLLECTION):
                    store.client.drop_collection(COLLECTION)
                still_real = store.client.has_collection(REAL_COLLECTION)
                still_e2e = store.client.has_collection(COLLECTION)
            finally:
                store.close()
            assert still_e2e is False
            assert still_real is before_collection
        assert leftover == {}
        assert after_docs == before_docs
        assert after_papers == before_papers


def test_pg_schema_view_and_check_constraints(world: World) -> None:
    with connect(world.url) as conn:
        relkind = conn.execute(
            """
            SELECT relkind
            FROM pg_class
            WHERE relname = 'v_searchable_properties'
              AND relnamespace = 'public'::regnamespace
            """
        ).fetchone()
        assert relkind is not None
        assert relkind[0] == "v"
        _insert_schema_parents(conn)
        _expect_check(
            conn,
            """
            INSERT INTO parsed_blocks (
                block_id, doc_id, parser_run_id, page_no, reading_order_idx,
                block_type, content_hash, table_grid_json
            ) VALUES (
                'e2e-schema-bad-table', 'e2e-schema-doc', 'e2e', 1, 1,
                'table', %(content_hash)s, NULL
            )
            """,
            {"content_hash": _sha("e2e-schema-bad-table")},
            "chk_pb_table_grid_required",
        )
        _expect_check(
            conn,
            _schema_prop_sql(),
            _schema_prop(
                prop_id="e2e-schema-bounds",
                si_lower=2,
                si_upper=1,
                review_status="pending_review",
                trust_level="model_extracted",
                value_role="typical",
                value_relation="exact",
                conflict_group_id=None,
            ),
            "chk_mp_si_bounds_order",
        )
        _expect_check(
            conn,
            _schema_prop_sql(),
            _schema_prop(
                prop_id="e2e-schema-group",
                si_lower=1,
                si_upper=1,
                review_status="auto_approved",
                trust_level="model_extracted",
                value_role="typical",
                value_relation="exact",
                conflict_group_id="e2e-schema-cg",
            ),
            "chk_mp_state_trust_matrix",
        )
        _expect_check(
            conn,
            _schema_prop_sql(),
            _schema_prop(
                prop_id="e2e-schema-role",
                si_lower=1,
                si_upper=1,
                review_status="auto_approved",
                trust_level="model_extracted",
                value_role="unspecified",
                value_relation="exact",
                conflict_group_id=None,
            ),
            "chk_mp_state_trust_matrix",
        )
        _expect_check(
            conn,
            _schema_prop_sql(),
            _schema_prop(
                prop_id="e2e-schema-plus",
                si_lower=None,
                si_upper=None,
                review_status="auto_approved",
                trust_level="model_extracted",
                value_role="typical",
                value_relation="plus_minus_unsupported",
                conflict_group_id=None,
            ),
            {"chk_mp_state_trust_matrix", "chk_mp_searchable_value_valid"},
        )
        conn.rollback()


def test_ingest_tds_v1_and_paper_enqueues_atomic_outbox(world: World) -> None:
    tds = _ingest(world, _tds_payload("185", "190"), _tds_metadata(TDS_V1, "v1"))
    paper = _ingest(world, _paper_payload(include_removed=True, include_new=False), _paper_metadata())
    assert tds.parse_status == "ready_for_index"
    assert paper.parse_status == "ready_for_index"
    assert "property_card" in world.stage["ingest_ops"][TDS_V1]
    assert "parsed_chunk" in world.stage["ingest_ops"][TDS_V1]
    assert world.stage["ingest_ops"][PAPER] == {"parsed_chunk"}
    assert tds.outbox_property_card_count == 2
    assert paper.outbox_property_card_count == 0
    with connect(world.url) as conn:
        for doc_id in (TDS_V1, PAPER):
            status = _one(
                conn,
                """
                SELECT parse_status, is_latest_revision
                FROM raw_documents WHERE doc_id = %(doc_id)s
                """,
                doc_id=doc_id,
            )
            assert status["parse_status"] == "ready_for_index"
            assert status["is_latest_revision"] is True
            active = _all(
                conn,
                """
                SELECT block_id, block_type, content_text, linked_footnote_text
                FROM parsed_blocks
                WHERE doc_id = %(doc_id)s AND is_active_parse
                """,
                doc_id=doc_id,
            )
            assert active
        props = _props(conn, TDS_V1)
        by_value = {row["raw_value_str"]: row for row in props}
        assert set(by_value) >= {"185", "190", "175", "250", "210", "180 ± 5"}
        primary_id = by_value["185"]["grade_id"]
        compare_id = by_value["175"]["grade_id"]
        assert primary_id != compare_id
        assert by_value["185"]["canonical_grade"] == PRIMARY
        assert by_value["190"]["canonical_grade"] == PRIMARY
        # ``e2e`` contains a digit, so the independent column is stored from
        # uppercased exact tokens. The grade_id is still distinct from primary.
        compare_canonical = by_value["175"]["canonical_grade"]
        assert compare_canonical.casefold() == COMPARE.casefold()
        assert compare_canonical != PRIMARY
        assert by_value["250"]["canonical_grade"] == PRIMARY
        assert by_value["210"]["canonical_grade"] == PRIMARY
        for value in ("185", "190", "175", "250", "210"):
            assert by_value[value]["review_status"] == "auto_approved", _brief(props)
            assert by_value[value]["value_role"] == "typical"
        assert by_value["180 ± 5"]["review_status"] == "pending_review"
        assert by_value["180 ± 5"]["value_relation"] == "plus_minus_unsupported"
        assert by_value["180 ± 5"]["canonical_grade"] == PRIMARY
        assert by_value["185"]["condition_state"] == "dry"
        assert by_value["185"]["condition_temp_c"] == 23
        assert by_value["185"]["condition_humidity_pct"] == 50
        assert "ISO 527" in (by_value["185"]["test_standard_raw"] or "")
        assert by_value["250"]["condition_load_mpa"] == 1.8
        assert by_value["210"]["condition_load_mpa"] == 0.45
        table = _table_block(conn, TDS_V1)
        assert FOOTNOTE_DRY in (table["linked_footnote_text"] or "")
        paper_props = _props(conn, PAPER)
        assert paper_props == []
        stable = _block_by_text(conn, PAPER, STABLE_PROSE)
        removed = _block_by_text(conn, PAPER, REMOVED_PROSE)
        world.stage["stable_block_id"] = stable["block_id"]
        world.stage["removed_block_id"] = removed["block_id"]
        world.stage["decoy_block_id"] = _block_by_text(conn, TDS_V1, DECOY_PROSE)["block_id"]
        world.stage["tds_table_id"] = table["block_id"]
        world.stage["paper_table_id"] = _table_block(conn, PAPER)["block_id"]
        world.stage["primary_grade_id"] = primary_id
        world.stage["compare_grade_id"] = compare_id
        world.stage["compare_canonical"] = compare_canonical


def test_dual_track_sync_and_reconcile_zero_diff(world: World) -> None:
    _require_stage(world, "tds_table_id", "compare_canonical")
    _drain(world)
    chunks = _chunks(world)
    prose = [
        chunk
        for chunk in chunks
        if chunk.doc_id == PAPER and chunk.chunk_kind == "parsed_chunk" and STABLE_PROSE in chunk.body_text
    ]
    tables = [
        chunk
        for chunk in chunks
        if chunk.chunk_id == world.stage["tds_table_id"] and chunk.block_type == "table"
    ]
    assert prose
    assert tables
    assert FOOTNOTE_DRY in tables[0].footnote_text
    cards = [chunk for chunk in chunks if chunk.chunk_kind == "property_card"]
    compare_canonical = world.stage["compare_canonical"]
    primary_cards = [chunk for chunk in cards if chunk.doc_id == TDS_V1 and PRIMARY in chunk.header_context]
    compare_cards = [
        chunk
        for chunk in cards
        if chunk.doc_id == TDS_V1 and compare_canonical in chunk.header_context
    ]
    assert len(primary_cards) == 1
    assert len(compare_cards) == 1
    primary_body = primary_cards[0].body_text
    assert "tensile_strength" in primary_body
    assert "185" in primary_body
    assert "190" in primary_body
    assert "hdt" in primary_body
    assert "temp=23" in primary_body
    assert "rh=50" in primary_body
    assert "load=1.8" in primary_body
    assert "180 ± 5" not in primary_body
    assert "175" in compare_cards[0].body_text
    assert "70G33L" in primary_cards[0].exact_tokens
    assert "70G30HSL" in compare_cards[0].exact_tokens
    assert PRIMARY in primary_cards[0].searchable_text
    assert compare_canonical in compare_cards[0].searchable_text
    paper_cards = [chunk for chunk in cards if chunk.doc_id == PAPER]
    assert paper_cards == []
    report = _reconcile(world)
    assert report.missing_parsed_chunks == []
    assert report.extra_parsed_chunks == []
    assert report.missing_property_cards == []
    assert report.extra_property_cards == []
    assert report.total_diff == 0


def test_mode_a_b_c_retrieval_and_ablation(world: World) -> None:
    _require_stage(world, "decoy_block_id")
    parsed = parse_structured_query(MODE_A_QUERY)
    assert parsed.grade == PRIMARY
    assert {item.property_name_std for item in parsed.predicates} == {"tensile_strength", "hdt"}
    mode_a = world.retriever.query(MODE_A_QUERY)
    assert mode_a.route.mode == "A"
    assert mode_a.route.routing_enabled is True
    assert mode_a.abstained is False
    gated = mode_a.gated_structured_facts
    assert gated is not None
    assert gated.abstained is False
    assert gated.rows
    assert {row.doc_id for row in gated.rows} == {TDS_V1}
    assert {row.doc_revision for row in gated.rows} == {"v1"}
    assert {row.canonical_grade for row in gated.rows} == {PRIMARY}
    names = {row.property_name_std for row in gated.rows}
    assert names == {"tensile_strength", "hdt"}
    hdt_rows = [row for row in gated.rows if row.property_name_std == "hdt"]
    assert {row.raw_value_str for row in hdt_rows} == {"250"}
    tensile_rows = [row for row in gated.rows if row.property_name_std == "tensile_strength"]
    assert {row.raw_value_str for row in tensile_rows} == {"185", "190"}
    assert gated.multi_source_values is True
    for row in gated.rows:
        assert row.citation.doc_id == TDS_V1
        assert row.citation.block_id == world.stage["tds_table_id"]
        assert row.citation.source_row_idx is not None
        assert row.citation.source_col_idx is not None
        assert row.citation.evidence_quote
    allowed = set(gated.allowed_block_ids)
    assert world.stage["tds_table_id"] in allowed
    assert world.stage["decoy_block_id"] not in allowed
    assert mode_a.supplementary_context
    for item in mode_a.supplementary_context:
        assert item.block_id in allowed or item.chunk_id in allowed
        assert world.stage["decoy_block_id"] not in {item.block_id, item.chunk_id}
    before = world.store.searches
    refused = world.retriever.query(UNPARSEABLE)
    assert refused.route.mode == "A"
    assert refused.abstained is True
    assert refused.abstention_reason == "structured_parse_failed"
    assert refused.gated_structured_facts is None
    assert world.store.searches == before
    mode_b = world.retriever.query(MODE_B_QUERY)
    assert mode_b.route.mode == "B"
    assert mode_b.gated_structured_facts is None
    roles = {item.evidence_role for item in mode_b.mechanism_context}
    assert "literature_text" in roles
    assert "raw_table_context" in roles
    assert "verified_property_card" in roles
    prose = [
        item
        for item in mode_b.mechanism_context
        if item.evidence_role == "literature_text" and STABLE_PROSE in item.body_text
    ]
    raw_tables = [
        item
        for item in mode_b.mechanism_context
        if item.evidence_role == "raw_table_context" and item.doc_id == PAPER
    ]
    cards = [
        item
        for item in mode_b.mechanism_context
        if item.evidence_role == "verified_property_card" and item.doc_id == TDS_V1
    ]
    assert prose and prose[0].can_promote_numbers_as_verified_fact is False
    assert raw_tables and raw_tables[0].can_promote_numbers_as_verified_fact is False
    assert cards and cards[0].can_promote_numbers_as_verified_fact is True
    rerank_docs = [
        document
        for query, documents in world.reranker.calls
        if query == MODE_B_QUERY
        for document in documents
        if "Dry as molded" in document
    ]
    assert rerank_docs
    formatted = rerank_docs[0]
    assert "[Header]" in formatted
    assert "[Footnote]" in formatted
    assert "Dry as molded" in formatted.split("[Footnote]", 1)[1]
    assert CAPTION in formatted.split("[Body]", 1)[0] or "Property" in formatted
    body = formatted.split("[Body]", 1)[1].split("[Footnote]", 1)[0]
    assert len(body.strip()) <= 2300
    assert PADDING not in formatted
    mode_c = world.retriever.query(MODE_C_QUERY)
    assert mode_c.route.mode == "C"
    assert mode_c.gated_structured_facts is not None
    assert mode_c.gated_structured_facts.rows
    assert mode_c.mechanism_context
    assert all(item.evidence_role != "gated_structured_facts" for item in mode_c.mechanism_context)
    e4a = world.retriever.query(MODE_A_QUERY, config=RetrievalConfig.for_experiment("E4a"))
    assert e4a.route.mode == "B"
    assert e4a.route.routing_enabled is False
    assert e4a.route.triggered_mode_a is False
    assert e4a.gated_structured_facts is None
    e4b_config = replace(RetrievalConfig.for_experiment("E4b"), top_k=20, recall_k=30)
    e4b = world.retriever.query(MODE_A_QUERY, config=e4b_config)
    assert e4b.route.mode == "A"
    assert e4b.route.routing_enabled is True
    assert e4b.experiment_id == "E4b"
    assert e4b.gated_structured_facts is not None
    assert e4b.gated_structured_facts.rows
    assert {row.doc_id for row in e4b.gated_structured_facts.rows} == {TDS_V1}


def test_review_cli_expert_defense_secondary_scan_and_last_card(world: World) -> None:
    _require_stage(world, "primary_grade_id")
    with connect(world.url) as conn:
        _seed_review_documents(conn)
        conflicting = persist_verified_properties(
            conn,
            [
                _exact(EXPERT_DOC, f"{EXPERT_DOC}-block", EXPERT_GRADE, SURVIVOR_MPA),
                _exact(EXPERT_DOC, f"{EXPERT_DOC}-block", EXPERT_GRADE, DROPPED_MPA),
            ],
        )
        expert = persist_verified_properties(
            conn,
            [_exact(EXPERT_DOC, f"{EXPERT_DOC}-block", EXPERT_GRADE, EXPERT_MPA)],
        )[0]
        assert conflicting[0].review_status == "conflict"
        assert expert.conflict_group_id == conflicting[0].conflict_group_id
        survivor = next(row for row in conflicting if row.si_lower == SURVIVOR_MPA)
        dropped = next(row for row in conflicting if row.si_lower == DROPPED_MPA)
        last = persist_verified_properties(
            conn,
            [_exact(LAST_DOC, f"{LAST_DOC}-block", LAST_GRADE, 140)],
        )[0]
        assert last.review_status == "auto_approved"
        _seed_scan_groups(conn)
        for doc_id, block_id in (
            (EXPERT_DOC, f"{EXPERT_DOC}-block"),
            (SCAN_DOC, f"{SCAN_DOC}-block"),
            (LAST_DOC, f"{LAST_DOC}-block"),
        ):
            _enqueue_parsed(conn, block_id, doc_id)
        enqueue_property_card_outbox(conn, LAST_GRADE, LAST_DOC, "UPSERT")
        world.stage["expert_prop"] = expert.prop_id
        world.stage["survivor_prop"] = survivor.prop_id
        world.stage["dropped_prop"] = dropped.prop_id
        world.stage["last_prop"] = last.prop_id
    _drain(world)
    last_card = property_card_chunk_id(LAST_GRADE, LAST_DOC)
    assert last_card in _chunk_ids(world)
    approved = _cli(
        world,
        ["approve", world.stage["expert_prop"], "--reviewer-note", "seed expert 180"],
    )
    assert approved[0] == 0
    assert approved[1]["review_status"] == "approved"
    assert approved[1]["trust_level"] == "expert_verified"
    rejected = _cli(
        world,
        ["reject", world.stage["dropped_prop"], "--reviewer-note", "drop 260"],
    )
    assert rejected[0] == 0
    assert world.stage["survivor_prop"] in rejected[1]["rechecked_singleton_ids"]
    with connect(world.url) as conn:
        rows = {row["prop_id"]: row for row in _props(conn, EXPERT_DOC)}
        assert rows[world.stage["expert_prop"]]["review_status"] == "approved"
        assert rows[world.stage["expert_prop"]]["trust_level"] == "expert_verified"
        assert rows[world.stage["dropped_prop"]]["review_status"] == "rejected"
        survivor_row = rows[world.stage["survivor_prop"]]
        assert survivor_row["review_status"] == "pending_review"
        assert survivor_row["trust_level"] == "model_extracted"
        assert survivor_row["conflict_group_id"] is None
        queue = _queue(conn, EXPERT_DOC, world.stage["survivor_prop"])
        open_rows = [row for row in queue if row["status"] == "open"]
        assert [row["reason_code"] for row in open_rows] == ["conflict_with_expert_verified"]
    blocked = _cli(
        world,
        ["approve", world.stage["survivor_prop"], "--reviewer-note", "second expert"],
    )
    assert blocked[0] == 2
    assert blocked[1]["code"] == "EXPERT_CONFLICT_BLOCKED"
    assert world.stage["expert_prop"] in blocked[1]["conflicting_prop_ids"]
    with connect(world.url) as conn:
        still = _one(
            conn,
            """
            SELECT review_status, trust_level FROM material_properties
            WHERE prop_id = %(prop_id)s
            """,
            prop_id=world.stage["survivor_prop"],
        )
        assert still["review_status"] == "pending_review"
        assert still["trust_level"] == "model_extracted"
    replaced = _cli(
        world,
        [
            "approve",
            world.stage["survivor_prop"],
            "--reviewer-note",
            "supersede 180",
            "--supersede-existing",
            world.stage["expert_prop"],
        ],
    )
    assert replaced[0] == 0
    assert replaced[1]["review_status"] == "approved"
    assert replaced[1]["trust_level"] == "expert_verified"
    assert replaced[1]["outbox_seq_ids"]
    with connect(world.url) as conn:
        rows = {row["prop_id"]: row for row in _props(conn, EXPERT_DOC)}
        assert rows[world.stage["expert_prop"]]["review_status"] == "rejected"
        assert rows[world.stage["survivor_prop"]]["review_status"] == "approved"
        assert rows[world.stage["survivor_prop"]]["trust_level"] == "expert_verified"
        assert rows[world.stage["survivor_prop"]]["si_lower"] == SURVIVOR_MPA
        card_ops = _all(
            conn,
            """
            SELECT op_type FROM milvus_sync_outbox
            WHERE doc_id = %(doc_id)s AND chunk_kind = 'property_card'
            ORDER BY seq_id
            """,
            doc_id=EXPERT_DOC,
        )
        assert any(row["op_type"] == "UPSERT" for row in card_ops)
    first_scan = _cli(world, ["reject", "e2e-scan-260", "--reviewer-note", "drop 260"])
    second_scan = _cli(world, ["reject", "e2e-scan-50", "--reviewer-note", "drop 50"])
    assert first_scan[0] == 0 and second_scan[0] == 0
    recovered = [
        payload
        for _code, payload in (first_scan, second_scan)
        if payload.get("restored_auto_approved_ids") and payload.get("secondary_conflict_groups")
    ]
    assert recovered
    with connect(world.url) as conn:
        scan_rows = {row["prop_id"]: row for row in _props(conn, SCAN_DOC)}
        assert scan_rows["e2e-scan-260"]["review_status"] == "rejected"
        assert scan_rows["e2e-scan-50"]["review_status"] == "rejected"
        left = scan_rows["e2e-scan-100"]
        right = scan_rows["e2e-scan-200"]
        assert left["review_status"] == "conflict"
        assert right["review_status"] == "conflict"
        assert left["conflict_group_id"] == right["conflict_group_id"]
        assert left["conflict_group_id"] not in {"e2e-cg-scan-a", "e2e-cg-scan-b"}
        for prop_id in ("e2e-scan-100", "e2e-scan-200"):
            assert _queue(conn, SCAN_DOC, prop_id)[0]["reason_code"] == "secondary_scan_conflict"
    _drain(world)
    assert last_card in _chunk_ids(world)
    last_reject = _cli(world, ["reject", world.stage["last_prop"], "--reviewer-note", "drop last"])
    assert last_reject[0] == 0
    _drain(world)
    assert last_card not in _chunk_ids(world)
    report = _reconcile(world)
    assert report.total_diff == 0
    assert report.missing_property_cards == []
    assert report.extra_property_cards == []


def test_revision_supersession_and_same_document_reparse(world: World) -> None:
    _require_stage(world, "stable_block_id")
    v2 = _ingest(world, _tds_payload("196", "198"), _tds_metadata(TDS_V2, "v2"))
    assert v2.doc_revision == "v2"
    assert TDS_V1 in v2.superseded_doc_ids
    paper = _ingest(
        world,
        _paper_payload(include_removed=False, include_new=True),
        _paper_metadata(),
        fresh=False,
    )
    assert paper.doc_id == PAPER
    _drain(world)
    with connect(world.url) as conn:
        v1 = _one(
            conn,
            """
            SELECT is_latest_revision FROM raw_documents WHERE doc_id = %(doc_id)s
            """,
            doc_id=TDS_V1,
        )
        v2_doc = _one(
            conn,
            """
            SELECT is_latest_revision, doc_revision FROM raw_documents
            WHERE doc_id = %(doc_id)s
            """,
            doc_id=TDS_V2,
        )
        assert v1["is_latest_revision"] is False
        assert v2_doc["is_latest_revision"] is True
        assert v2_doc["doc_revision"] == "v2"
        old_props = _props(conn, TDS_V1)
        assert old_props
        assert {row["review_status"] for row in old_props} == {"superseded"}
        new_props = _props(conn, TDS_V2)
        by_value = {row["raw_value_str"]: row for row in new_props}
        assert by_value["196"]["review_status"] == "auto_approved"
        assert by_value["198"]["review_status"] == "auto_approved"
        assert by_value["196"]["canonical_grade"] == PRIMARY
        visible = _all(
            conn,
            """
            SELECT doc_id, doc_revision, raw_value_str
            FROM v_searchable_properties
            WHERE doc_id LIKE 'e2e-tds-%%'
            """,
        )
        assert visible
        assert {row["doc_id"] for row in visible} == {TDS_V2}
        assert {row["doc_revision"] for row in visible} == {"v2"}
        assert "185" not in {row["raw_value_str"] for row in visible}
        stable = _block_by_text(conn, PAPER, STABLE_PROSE)
        removed = _one(
            conn,
            """
            SELECT block_id, is_active_parse FROM parsed_blocks
            WHERE block_id = %(block_id)s
            """,
            block_id=world.stage["removed_block_id"],
        )
        added = _block_by_text(conn, PAPER, NEW_PROSE)
        assert stable["block_id"] == world.stage["stable_block_id"]
        assert stable["is_active_parse"] is True
        assert removed["is_active_parse"] is False
        assert added["is_active_parse"] is True
        world.stage["new_block_id"] = added["block_id"]
        world.stage["v2_table_id"] = _table_block(conn, TDS_V2)["block_id"]
    ids = _chunk_ids(world)
    assert world.stage["removed_block_id"] not in ids
    assert world.stage["stable_block_id"] in ids
    assert world.stage["new_block_id"] in ids
    assert world.stage["tds_table_id"] not in ids
    assert world.stage["v2_table_id"] in ids
    v2_cards = [
        chunk
        for chunk in _chunks(world)
        if chunk.chunk_kind == "property_card" and chunk.doc_id == TDS_V2 and PRIMARY in chunk.header_context
    ]
    assert len(v2_cards) == 1
    assert "196" in v2_cards[0].body_text
    assert "185" not in v2_cards[0].body_text
    v1_cards = [
        chunk
        for chunk in _chunks(world)
        if chunk.chunk_kind == "property_card" and chunk.doc_id == TDS_V1
    ]
    assert v1_cards == []
    refreshed = world.retriever.query(MODE_A_QUERY)
    assert refreshed.gated_structured_facts is not None
    assert {row.doc_id for row in refreshed.gated_structured_facts.rows} == {TDS_V2}
    assert {row.doc_revision for row in refreshed.gated_structured_facts.rows} == {"v2"}
    assert "185" not in {row.raw_value_str for row in refreshed.gated_structured_facts.rows}
    report = _reconcile(world)
    assert report.missing_parsed_chunks == []
    assert report.extra_parsed_chunks == []
    assert report.missing_property_cards == []
    assert report.extra_property_cards == []
    assert report.total_diff == 0


def test_fastapi_and_fastmcp_over_live_synced_data(world: World) -> None:
    _require_stage(world, "v2_table_id", "primary_grade_id", "compare_grade_id")
    with connect(world.url) as conn:
        tensile = _all(
            conn,
            """
            SELECT prop_id, block_id, raw_value_str
            FROM material_properties
            WHERE doc_id = %(doc_id)s
              AND property_name_std = 'tensile_strength'
              AND raw_value_str = '196'
              AND review_status = 'auto_approved'
            """,
            doc_id=TDS_V2,
        )
        assert len(tensile) == 1
        fact = tensile[0]
    service = PolymerKBService(database_url=world.url, retriever=world.retriever)
    mcp = create_mcp_server(service)
    tensile_query = {
        "grade": PRIMARY,
        "predicates": [
            {"property_name_std": "tensile_strength", "comparator": "gte", "value_si": 150}
        ],
    }
    hdt_query = {
        "grade": PRIMARY,
        "predicates": [{"property_name_std": "hdt", "comparator": "gt", "value_si": 200}],
    }
    with TestClient(create_app(service)) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        primary = client.get("/api/v1/entities/resolve", params={"query": PRIMARY})
        compare = client.get("/api/v1/entities/resolve", params={"query": COMPARE})
        assert primary.status_code == 200, primary.text
        assert compare.status_code == 200, compare.text
        primary_match = primary.json()["matches"][0]
        compare_match = compare.json()["matches"][0]
        assert primary_match["canonical_grade"] == PRIMARY
        assert primary_match["grade_id"] == world.stage["primary_grade_id"]
        assert compare_match["canonical_grade"] == world.stage["compare_canonical"]
        assert compare_match["canonical_grade"].casefold() == COMPARE.casefold()
        assert compare_match["grade_id"] == world.stage["compare_grade_id"]
        assert primary_match["grade_id"] != compare_match["grade_id"]
        tensile_http = client.post("/api/v1/query/properties", json=tensile_query)
        hdt_http = client.post("/api/v1/query/properties", json=hdt_query)
        assert tensile_http.status_code == 200, tensile_http.text
        assert hdt_http.status_code == 200, hdt_http.text
        _assert_tensile_gate(tensile_http.json())
        _assert_hdt_buckets(hdt_http.json())
        mode_a = client.post("/api/v1/query", json={"query": MODE_A_QUERY, "top_k": 20})
        mode_b = client.post("/api/v1/query", json={"query": MODE_B_QUERY, "top_k": 20})
        mode_c = client.post("/api/v1/query", json={"query": MODE_C_QUERY, "top_k": 20})
        assert mode_a.status_code == 200, mode_a.text
        assert mode_b.status_code == 200, mode_b.text
        assert mode_c.status_code == 200, mode_c.text
        assert mode_a.json()["route"]["mode"] == "A"
        assert {row["doc_revision"] for row in mode_a.json()["gated_structured_facts"]["rows"]} == {"v2"}
        assert mode_b.json()["route"]["mode"] == "B"
        assert mode_b.json()["gated_structured_facts"] is None
        assert mode_b.json()["mechanism_context"]
        assert mode_c.json()["route"]["mode"] == "C"
        assert mode_c.json()["gated_structured_facts"]["rows"]
        assert mode_c.json()["mechanism_context"]
        literature = client.post(
            "/api/v1/search/literature",
            json={"query": MODE_B_QUERY, "top_k": 20, "doc_type": "PAPER"},
        )
        assert literature.status_code == 200, literature.text
        paper_rows = literature.json()["results"]
        assert any(STABLE_PROSE in item["body_text"] for item in paper_rows)
        assert any(item["evidence_role"] == "raw_table_context" for item in paper_rows)
        assert all(item["doc_type"] == "PAPER" for item in paper_rows)
        evidence = client.get(
            f"/api/v1/evidence/{fact['block_id']}",
            params={"prop_id": fact["prop_id"]},
        )
        assert evidence.status_code == 200, evidence.text
        body = evidence.json()
        assert body["found"] is True
        assert FOOTNOTE_DRY in (body["linked_footnote_text"] or "")
        assert body["property_fact"]["prop_id"] == fact["prop_id"]
        assert body["property_fact"]["doc_revision"] == "v2"
        assert body["property_fact"]["citation"]["evidence_quote"] == "196"
        revisions = client.get(f"/api/v1/documents/{TDS_V2}/revisions")
        assert revisions.status_code == 200, revisions.text
        revision_body = revisions.json()
        assert revision_body["latest_doc_id"] == TDS_V2
        by_doc = {item["doc_id"]: item for item in revision_body["revisions"]}
        assert set(by_doc) >= {TDS_V1, TDS_V2}
        assert by_doc[TDS_V1]["is_latest_revision"] is False
        assert by_doc[TDS_V1]["property_status_counts"].get("superseded", 0) > 0
        assert by_doc[TDS_V2]["is_latest_revision"] is True
        assert by_doc[TDS_V2]["doc_revision"] == "v2"
    listed = asyncio.run(mcp.list_tools())
    assert {tool.name for tool in listed} == MCP_TOOLS
    mcp_primary = _tool(mcp, "resolve_material_entity", {"query": PRIMARY})
    mcp_compare = _tool(mcp, "resolve_material_entity", {"query": COMPARE})
    assert mcp_primary["matches"][0]["grade_id"] == world.stage["primary_grade_id"]
    assert mcp_compare["matches"][0]["grade_id"] == world.stage["compare_grade_id"]
    mcp_tensile = _tool(mcp, "query_structured_properties", tensile_query)
    mcp_hdt = _tool(mcp, "query_structured_properties", hdt_query)
    _assert_tensile_gate(mcp_tensile)
    _assert_hdt_buckets(mcp_hdt)
    mcp_literature = _tool(
        mcp,
        "search_literature_evidence",
        {"query": MODE_B_QUERY, "doc_type": "PAPER", "top_k": 20},
    )
    assert any(item["evidence_role"] == "literature_text" for item in mcp_literature["results"])
    assert any(
        item["evidence_role"] == "raw_table_context"
        and item["can_promote_numbers_as_verified_fact"] is False
        for item in mcp_literature["results"]
    )
    mcp_evidence = _tool(
        mcp,
        "get_evidence_source",
        {"block_id": fact["block_id"], "prop_id": fact["prop_id"]},
    )
    assert mcp_evidence["linked_footnote_text"]
    assert FOOTNOTE_DRY in mcp_evidence["linked_footnote_text"]
    assert mcp_evidence["property_fact"]["citation"]["block_id"] == fact["block_id"]
    assert mcp_evidence["property_fact"]["conditions"]["condition_temp_c"] == 23
    assert mcp_evidence["property_fact"]["value_role"] == "typical"
    assert mcp_evidence["property_fact"]["review_status"] == "auto_approved"
    assert mcp_evidence["property_fact"]["trust_level"] == "model_extracted"
    assert mcp_evidence["property_fact"]["doc_revision"] == "v2"


def test_awr_physical_isolation_and_offline_independence(world: World) -> None:
    del world
    roots = [ROOT / "src" / "polymer_kb"]
    eval_root = ROOT / "eval"
    if eval_root.exists():
        roots.append(eval_root)
    hits: list[str] = []
    scanned = 0
    for root in roots:
        for path in root.rglob("*.py"):
            scanned += 1
            hits.extend(_awr_imports(path))
    assert scanned > 0
    assert hits == []
    with tempfile.TemporaryDirectory(prefix="e2e-awr-") as tmp:
        hook = Path(tmp) / "sitecustomize.py"
        hook.write_text(_SITECUSTOMIZE, encoding="utf-8")
        env = os.environ.copy()
        for key in list(env):
            if key.upper().startswith("AWR_"):
                env.pop(key, None)
        path_parts = [
            part
            for part in env.get("PATH", "").split(os.pathsep)
            if part and "awr" not in Path(part).name.casefold()
        ]
        env["PATH"] = os.pathsep.join(path_parts)
        env["PYTHONPATH"] = (
            str(tmp) + os.pathsep + str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
        )
        completed = subprocess.run(
            [sys.executable, "-c", _OFFLINE_CHILD],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "ok" in completed.stdout
    assert "AWR is offline" not in completed.stderr
    assert "Error" not in completed.stderr


def _ingest(
    world: World,
    payload: list[dict[str, Any]],
    metadata: DocumentMetadata,
    *,
    fresh: bool = True,
) -> Any:
    cache = world.tmp / (metadata.doc_id or "doc")
    client = ScriptedDashScope().client(cache)
    with connect(world.url) as conn:
        prior_seq = _one(
            conn,
            """
            SELECT COALESCE(MAX(seq_id), 0) AS seq_id
            FROM milvus_sync_outbox
            WHERE doc_id = %(doc_id)s
            """,
            doc_id=metadata.doc_id,
        )["seq_id"]
        result = ingest_mineru_payload(
            conn,
            payload,
            metadata,
            dashscope_client=client,
            enable_headerless_table_merge=False,
            extract_text_blocks="auto",
        )
        status = _one(
            conn,
            "SELECT parse_status FROM raw_documents WHERE doc_id = %(doc_id)s",
            doc_id=result.doc_id,
        )
        assert status["parse_status"] == "ready_for_index"
        kinds = _outbox_kinds(conn, result.doc_id)
        assert "parsed_chunk" in kinds
        blocks = _all(
            conn,
            """
            SELECT block_id FROM parsed_blocks
            WHERE doc_id = %(doc_id)s AND is_active_parse
            """,
            doc_id=result.doc_id,
        )
        assert blocks
        with connect(world.url) as other:
            if fresh:
                hidden = other.execute(
                    "SELECT count(*) FROM raw_documents WHERE doc_id = %s",
                    (result.doc_id,),
                ).fetchone()
                assert hidden is not None and hidden[0] == 0
            leaked = other.execute(
                """
                SELECT count(*) FROM milvus_sync_outbox
                WHERE doc_id = %s AND seq_id > %s
                """,
                (result.doc_id, prior_seq),
            ).fetchone()
        assert leaked is not None and leaked[0] == 0
        world.stage.setdefault("ingest_ops", {})[result.doc_id] = kinds
    return result


def _tds_metadata(doc_id: str, revision: str) -> DocumentMetadata:
    return DocumentMetadata(
        doc_id=doc_id,
        sha256=_sha(f"payload:{doc_id}:{revision}"),
        revision_group_key=TDS_GROUP,
        doc_revision=revision,
        doc_type="TDS",
        polymer_family="PA66",
        manufacturer="e2e-DuPont",
        file_name=f"{doc_id}.pdf",
        primary_canonical_grade=PRIMARY,
    )


def _paper_metadata() -> DocumentMetadata:
    return DocumentMetadata(
        doc_id=PAPER,
        sha256=_sha("payload:e2e-paper-v1"),
        revision_group_key=PAPER_GROUP,
        doc_revision="v1",
        doc_type="PAPER",
        polymer_family="PA66",
        file_name="e2e-paper-v1.pdf",
    )


def _tds_payload(first: str, second: str) -> list[dict[str, Any]]:
    html = _html(
        ["Property", "Test Standard", PRIMARY, COMPARE, "Unit"],
        [
            ["Tensile Strength", "ISO 527", f"{first}<sup>1</sup>", "175", "MPa"],
            ["Tensile Strength", "ISO 527", f"{second}<sup>1</sup>", "", "MPa"],
            ["HDT", "ISO 75", "250<sup>2</sup>", "", "°C"],
            ["HDT", "ISO 75", "210<sup>3</sup>", "", "°C"],
            ["Tensile Strength", "ISO 527", "180 ± 5<sup>1</sup>", "", "MPa"],
            ["Notes", "", PADDING, "", ""],
        ],
    )
    return [
        _text(0, DECOY_PROSE, y0=20, y1=60),
        _table(
            0,
            html,
            CAPTION,
            [FOOTNOTE_DRY, FOOTNOTE_HDT_18, FOOTNOTE_HDT_045],
            y0=80,
            y1=520,
        ),
    ]


def _paper_payload(*, include_removed: bool, include_new: bool) -> list[dict[str, Any]]:
    html = (
        "<table><tbody><tr><td>tensile modulus</td>"
        "<td>9.5 GPa<sup>1</sup></td></tr></tbody></table>"
    )
    items = [_text(0, STABLE_PROSE, y0=40, y1=80)]
    if include_removed:
        items.append(_text(0, REMOVED_PROSE, y0=90, y1=130))
    items.append(
        _table(
            0,
            html,
            "HEADERLESS-UNMERGED raw paper table",
            [PAPER_FOOTNOTE],
            y0=160,
            y1=280,
        )
    )
    if include_new:
        items.append(_text(0, NEW_PROSE, y0=300, y1=340))
    return items


def _html(headers: list[str], rows: list[list[str]]) -> str:
    head = "".join(f"<th>{cell}</th>" for cell in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _table(
    page_idx: int,
    html: str,
    caption: str,
    footnotes: list[str],
    *,
    y0: float,
    y1: float,
) -> dict[str, Any]:
    return {
        "type": "table",
        "page_idx": page_idx,
        "bbox": [40, y0, 560, y1],
        "page_size": PAGE,
        "table_body": html,
        "table_caption": [caption],
        "table_footnote": footnotes,
    }


def _text(page_idx: int, text: str, *, y0: float, y1: float) -> dict[str, Any]:
    return {
        "type": "text",
        "page_idx": page_idx,
        "bbox": [40, y0, 560, y1],
        "page_size": PAGE,
        "text": text,
    }


def _candidates_for(user: dict[str, Any]) -> list[dict[str, Any]]:
    if user.get("block_type") != "table":
        return []
    grid = user.get("table_grid_json") or {}
    header_count = int(grid.get("header_row_count") or 0)
    found: list[dict[str, Any]] = []
    for row_index, row in enumerate(grid.get("cells") or []):
        if row_index < header_count:
            continue
        for col_index, cell in enumerate(row):
            text = " ".join(str(cell.get("text") or "").split())
            if not text or text not in _RULES:
                continue
            rule = _RULES[text]
            headers = tuple(cell.get("col_headers") or [])
            found.append(
                {
                    "property_name_std": rule["property_name_std"],
                    "property_name_raw": rule["property_name_std"],
                    "grade_raw": None,
                    "value_role": None,
                    "raw_value_str": text,
                    "raw_unit": rule["raw_unit"],
                    "test_standard_raw": rule.get("test_standard_raw"),
                    "condition_state": rule.get("condition_state"),
                    "condition_temp_c": rule.get("condition_temp_c"),
                    "condition_humidity_pct": rule.get("condition_humidity_pct"),
                    "condition_frequency_hz": None,
                    "condition_thickness_mm": None,
                    "condition_load_mpa": rule.get("condition_load_mpa"),
                    "source_row_idx": row_index,
                    "source_col_idx": col_index,
                    "bound_col_header": headers[-1] if headers else None,
                    "bound_footnote_markers": [],
                    "evidence_quote": text,
                    "evidence_page": user.get("page_no") or 1,
                }
            )
    if not found:
        raise AssertionError(f"table produced no scripted cells: {user.get('caption')}")
    return found


def _exact(doc_id: str, block_id: str, grade_id: str, value: float) -> VerifiedPropertyDraft:
    number = int(value) if float(value).is_integer() else value
    return VerifiedPropertyDraft(
        doc_id=doc_id,
        block_id=block_id,
        grade_id=grade_id,
        property_category="Mechanical",
        property_name_std="tensile_strength",
        property_name_raw="Tensile Strength",
        value_role="typical",
        raw_value_str=str(number),
        raw_unit="MPa",
        value_relation="exact",
        si_lower=float(value),
        si_upper=float(value),
        si_lower_inclusive=True,
        si_upper_inclusive=True,
        is_approximate=False,
        si_unit="MPa",
        condition_state="dry",
        test_standard_raw="ISO 527-2/1A",
        test_standard_family="ISO 527",
        specimen_code="1A",
        trust_level="model_extracted",
        review_status="auto_approved",
        verifier_report_json={"passed": True, "reason_codes": []},
        evidence_quote=f"{number} MPa",
        evidence_page=1,
    )


def _seed_review_documents(conn: Any) -> None:
    specs = (
        (EXPERT_DOC, EXPERT_GRADE, EXPERT_CANON, "e2e-rev-review-expert"),
        (SCAN_DOC, SCAN_GRADE, SCAN_CANON, "e2e-rev-review-scan"),
        (LAST_DOC, LAST_GRADE, LAST_CANON, "e2e-rev-review-last"),
    )
    for doc_id, grade_id, canonical, group in specs:
        conn.execute(
            """
            INSERT INTO material_grades (
                grade_id, canonical_grade, polymer_family, manufacturer
            ) VALUES (%s, %s, 'PA66', 'e2e-DuPont')
            """,
            (grade_id, canonical),
        )
        conn.execute(
            """
            INSERT INTO raw_documents (
                doc_id, sha256, revision_group_key, doc_revision, is_latest_revision,
                doc_type, polymer_family, manufacturer, scope_tag, parse_status, file_name
            ) VALUES (
                %s, %s, %s, 'v1', TRUE,
                'TDS', 'PA66', 'e2e-DuPont', 'public', 'ready_for_index', %s
            )
            """,
            (doc_id, _sha("doc:" + doc_id), group, doc_id + ".pdf"),
        )
        conn.execute(
            """
            INSERT INTO parsed_blocks (
                block_id, doc_id, parser_run_id, page_no, reading_order_idx,
                block_type, content_text, content_hash
            ) VALUES (%s, %s, 'e2e', 1, 0, 'text', %s, %s)
            """,
            (
                f"{doc_id}-block",
                doc_id,
                "e2e review seed block without measurements.",
                _sha("block:" + doc_id),
            ),
        )


def _seed_scan_groups(conn: Any) -> None:
    _insert_conflict(conn, "e2e-scan-100", 100, "e2e-cg-scan-a")
    _insert_conflict(conn, "e2e-scan-260", 260, "e2e-cg-scan-a")
    _insert_conflict(conn, "e2e-scan-200", 200, "e2e-cg-scan-b")
    _insert_conflict(conn, "e2e-scan-50", 50, "e2e-cg-scan-b")


def _insert_conflict(conn: Any, prop_id: str, value: float, group_id: str) -> None:
    conn.execute(
        """
        INSERT INTO material_properties (
            prop_id, doc_id, block_id, grade_id,
            property_category, property_name_std, property_name_raw,
            value_role, raw_value_str, raw_unit, value_relation,
            si_lower, si_lower_inclusive, si_upper, si_upper_inclusive,
            is_approximate, si_unit,
            test_standard_raw, test_standard_family, specimen_code,
            condition_state, trust_level, review_status, conflict_group_id,
            is_latest_revision, verifier_report_json, evidence_quote, evidence_page
        ) VALUES (
            %(prop_id)s, %(doc_id)s, %(block_id)s, %(grade_id)s,
            'Mechanical', 'tensile_strength', 'Tensile Strength',
            'typical', %(raw)s, 'MPa', 'exact',
            %(si)s, TRUE, %(si)s, TRUE,
            FALSE, 'MPa',
            'ISO 527-2/1A', 'ISO 527', '1A',
            'dry', 'model_extracted', 'conflict', %(group_id)s,
            TRUE, %(report)s, %(quote)s, 1
        )
        """,
        {
            "prop_id": prop_id,
            "doc_id": SCAN_DOC,
            "block_id": f"{SCAN_DOC}-block",
            "grade_id": SCAN_GRADE,
            "raw": str(int(value)),
            "quote": str(int(value)),
            "si": value,
            "group_id": group_id,
            "report": Jsonb({"passed": True, "reason_codes": []}),
        },
    )


def _enqueue_parsed(conn: Any, block_id: str, doc_id: str) -> None:
    conn.execute(
        """
        INSERT INTO milvus_sync_outbox (
            chunk_id, chunk_kind, doc_id, grade_id, op_type
        ) VALUES (%(chunk_id)s, 'parsed_chunk', %(doc_id)s, NULL, 'UPSERT')
        """,
        {"chunk_id": block_id, "doc_id": doc_id},
    )


def _cli(world: World, args: list[str]) -> tuple[int, dict[str, Any]]:
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = review_main([*args, "--database-url", world.url, "--json"])
    text = buffer.getvalue().strip()
    payload = json.loads(text) if text else {}
    return code, payload


def _drain(world: World) -> None:
    MilvusSyncWorker(
        world.url,
        world.store,
        world.embed,
        doc_id_prefix="e2e-",
    ).drain()


def _reconcile(world: World) -> Any:
    with connect(world.url) as conn:
        return check_reconcile(conn, world.store, doc_id_prefix="e2e-")


def _chunks(world: World) -> list[Any]:
    return world.store.get_chunks(world.store.list_chunk_ids())


def _chunk_ids(world: World) -> set[str]:
    return set(world.store.list_chunk_ids())


def _assert_tensile_gate(payload: dict[str, Any]) -> None:
    assert payload["abstained"] is False
    assert payload["multi_source_values"] is True
    assert payload["multi_condition_bucket_warning"] is False
    rows = payload["rows"]
    assert {row["raw_value_str"] for row in rows} == {"196", "198"}
    assert {row["doc_revision"] for row in rows} == {"v2"}
    assert {row["doc_id"] for row in rows} == {TDS_V2}
    for row in rows:
        assert row["trust_level"] == "model_extracted"
        assert row["review_status"] == "auto_approved"
        assert row["value_role"] == "typical"
        assert row["canonical_grade"] == PRIMARY
        citation = row["citation"]
        assert citation["doc_id"] == TDS_V2
        assert citation["block_id"]
        assert citation["source_row_idx"] is not None
        assert citation["source_col_idx"] is not None
        assert citation["evidence_quote"] == row["raw_value_str"]
        conditions = row["conditions"]
        assert conditions["condition_state"] == "dry"
        assert conditions["condition_temp_c"] == 23
        assert conditions["condition_humidity_pct"] == 50
        assert conditions["condition_load_mpa"] is None
        assert "ISO 527" in (conditions["test_standard_raw"] or "")
        assert "test_standard_family" in conditions
        assert "specimen_code" in conditions
        assert "condition_thickness_mm" in conditions
        assert "condition_frequency_hz" in conditions


def _assert_hdt_buckets(payload: dict[str, Any]) -> None:
    assert payload["abstained"] is False
    assert payload["multi_condition_bucket_warning"] is True
    rows = payload["rows"]
    assert {row["raw_value_str"] for row in rows} == {"250", "210"}
    loads = {row["conditions"]["condition_load_mpa"] for row in rows}
    assert loads == {1.8, 0.45}
    assert all(row["doc_revision"] == "v2" for row in rows)
    assert all(row["value_role"] == "typical" for row in rows)
    assert len(payload["buckets"]) >= 2


def _tool(server: Any, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    result = asyncio.run(server.call_tool(name, arguments))
    assert result.is_error is False, result.content
    payload = result.structured_content
    assert isinstance(payload, dict)
    return payload


def _insert_schema_parents(conn: Any) -> None:
    conn.execute(
        """
        INSERT INTO raw_documents (
            doc_id, sha256, revision_group_key, doc_revision,
            doc_type, polymer_family, scope_tag, parse_status
        ) VALUES (
            'e2e-schema-doc', %s, 'e2e-schema-group', 'v1',
            'TDS', 'PA66', 'public', 'pending'
        )
        """,
        (_sha("e2e-schema-doc"),),
    )
    conn.execute(
        """
        INSERT INTO material_grades (
            grade_id, canonical_grade, polymer_family
        ) VALUES ('e2e-schema-grade', 'e2e-SchemaGrade', 'PA66')
        """
    )
    conn.execute(
        """
        INSERT INTO parsed_blocks (
            block_id, doc_id, parser_run_id, page_no, reading_order_idx,
            block_type, content_text, content_hash
        ) VALUES (
            'e2e-schema-block', 'e2e-schema-doc', 'e2e', 1, 0,
            'text', 'e2e schema parent', %s
        )
        """,
        (_sha("e2e-schema-block"),),
    )


def _schema_prop_sql() -> str:
    return """
        INSERT INTO material_properties (
            prop_id, doc_id, block_id, grade_id,
            property_category, property_name_std,
            value_role, value_relation,
            si_lower, si_upper,
            condition_state, trust_level, review_status, conflict_group_id
        ) VALUES (
            %(prop_id)s, 'e2e-schema-doc', 'e2e-schema-block', 'e2e-schema-grade',
            'Mechanical', 'tensile_strength',
            %(value_role)s, %(value_relation)s,
            %(si_lower)s, %(si_upper)s,
            'unspecified', %(trust_level)s, %(review_status)s, %(conflict_group_id)s
        )
    """


def _schema_prop(**overrides: Any) -> dict[str, Any]:
    return overrides


def _expect_check(
    conn: Any,
    sql: str,
    params: dict[str, Any],
    name: str | set[str],
) -> None:
    allowed = {name} if isinstance(name, str) else name
    with pytest.raises(CheckViolation) as caught, conn.transaction():
        conn.execute(sql, params)
    assert caught.value.diag.constraint_name in allowed


def _props(conn: Any, doc_id: str) -> list[dict[str, Any]]:
    return _all(
        conn,
        """
        SELECT p.prop_id, p.doc_id, p.block_id, p.grade_id, g.canonical_grade,
               p.property_name_std, p.raw_value_str, p.value_role, p.value_relation,
               p.review_status, p.trust_level, p.conflict_group_id, p.si_lower,
               p.condition_state, p.condition_temp_c, p.condition_humidity_pct,
               p.condition_load_mpa, p.test_standard_raw, p.verifier_report_json
        FROM material_properties p
        JOIN material_grades g ON g.grade_id = p.grade_id
        WHERE p.doc_id = %(doc_id)s
        ORDER BY p.property_name_std, p.raw_value_str
        """,
        doc_id=doc_id,
    )


def _table_block(conn: Any, doc_id: str) -> dict[str, Any]:
    rows = _all(
        conn,
        """
        SELECT block_id, linked_footnote_text, content_text
        FROM parsed_blocks
        WHERE doc_id = %(doc_id)s AND block_type = 'table' AND is_active_parse
        """,
        doc_id=doc_id,
    )
    assert len(rows) == 1, rows
    return rows[0]


def _block_by_text(conn: Any, doc_id: str, text: str) -> dict[str, Any]:
    rows = _all(
        conn,
        """
        SELECT block_id, is_active_parse, content_text
        FROM parsed_blocks
        WHERE doc_id = %(doc_id)s AND content_text = %(text)s
        """,
        doc_id=doc_id,
        text=text,
    )
    assert len(rows) == 1, [row["block_id"] for row in rows]
    return rows[0]


def _queue(conn: Any, doc_id: str, prop_id: str) -> list[dict[str, Any]]:
    return _all(
        conn,
        """
        SELECT reason_code, status
        FROM review_queue
        WHERE doc_id = %(doc_id)s AND prop_id = %(prop_id)s
        ORDER BY review_id
        """,
        doc_id=doc_id,
        prop_id=prop_id,
    )


def _outbox_kinds(conn: Any, doc_id: str) -> set[str]:
    rows = _all(
        conn,
        """
        SELECT DISTINCT chunk_kind
        FROM milvus_sync_outbox
        WHERE doc_id = %(doc_id)s AND op_type = 'UPSERT' AND status = 'pending'
        """,
        doc_id=doc_id,
    )
    return {row["chunk_kind"] for row in rows}


def _brief(rows: list[dict[str, Any]]) -> str:
    compact = []
    for row in rows:
        report = row.get("verifier_report_json") or {}
        reasons = report.get("reason_codes") if isinstance(report, dict) else report
        compact.append(
            {
                "value": row.get("raw_value_str"),
                "grade": row.get("canonical_grade"),
                "status": row.get("review_status"),
                "relation": row.get("value_relation"),
                "reasons": reasons,
            }
        )
    return json.dumps(compact, ensure_ascii=False)


def _one(conn: Any, sql: str, **params: Any) -> dict[str, Any]:
    rows = _all(conn, sql, **params)
    assert len(rows) == 1, rows
    return rows[0]


def _all(conn: Any, sql: str, **params: Any) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(sql, params)
        return [dict(row) for row in cursor.fetchall()]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _require_stage(world: World, *keys: str) -> None:
    missing = [key for key in keys if key not in world.stage]
    assert not missing, f"earlier e2e stage did not record {missing}"


def _purge(conn: Any) -> None:
    conn.execute(
        """
        DELETE FROM raw_documents
        WHERE doc_id LIKE %(prefix)s OR revision_group_key LIKE %(prefix)s
        """,
        {"prefix": PREFIX},
    )
    conn.execute(
        """
        DELETE FROM entity_relations
        WHERE doc_id LIKE %(prefix)s
           OR source_grade_id LIKE %(prefix)s
           OR target_grade_id LIKE %(prefix)s
           OR source_grade_id IN (
                SELECT grade_id FROM material_grades
                WHERE canonical_grade ILIKE %(prefix)s
           )
           OR target_grade_id IN (
                SELECT grade_id FROM material_grades
                WHERE canonical_grade ILIKE %(prefix)s
           )
        """,
        {"prefix": PREFIX},
    )
    conn.execute(
        """
        DELETE FROM material_grades g
        WHERE (g.canonical_grade ILIKE %(prefix)s OR g.grade_id LIKE %(prefix)s)
          AND NOT EXISTS (
                SELECT 1 FROM material_properties p WHERE p.grade_id = g.grade_id
          )
        """,
        {"prefix": PREFIX},
    )


def _residue(conn: Any) -> dict[str, int]:
    checks = {
        "docs": """
            SELECT count(*) FROM raw_documents
            WHERE doc_id LIKE %(prefix)s OR revision_group_key LIKE %(prefix)s
        """,
        "blocks": """
            SELECT count(*) FROM parsed_blocks
            WHERE doc_id LIKE %(prefix)s OR block_id LIKE %(prefix)s
        """,
        "props": "SELECT count(*) FROM material_properties WHERE doc_id LIKE %(prefix)s",
        "queue": "SELECT count(*) FROM review_queue WHERE doc_id LIKE %(prefix)s",
        "outbox": "SELECT count(*) FROM milvus_sync_outbox WHERE doc_id LIKE %(prefix)s",
        "grades": """
            SELECT count(*) FROM material_grades
            WHERE canonical_grade ILIKE %(prefix)s OR grade_id LIKE %(prefix)s
        """,
        "aliases": """
            SELECT count(*) FROM entity_aliases
            WHERE alias_text ILIKE %(prefix)s
               OR alias_normalized ILIKE %(prefix)s
               OR grade_id LIKE %(prefix)s
               OR grade_id IN (
                    SELECT grade_id FROM material_grades
                    WHERE canonical_grade ILIKE %(prefix)s
               )
        """,
        "relations": """
            SELECT count(*) FROM entity_relations
            WHERE doc_id LIKE %(prefix)s
               OR source_grade_id LIKE %(prefix)s
               OR target_grade_id LIKE %(prefix)s
        """,
    }
    leftover: dict[str, int] = {}
    for name, sql in checks.items():
        count = int(conn.execute(sql, {"prefix": PREFIX}).fetchone()[0])
        if count:
            leftover[name] = count
    return leftover


def _non_e2e_docs(conn: Any) -> set[str]:
    rows = conn.execute(
        "SELECT doc_id FROM raw_documents WHERE doc_id NOT LIKE 'e2e-%%'"
    ).fetchall()
    return {row[0] for row in rows}


def _awr_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "awr" or alias.name.startswith("awr."):
                    hits.append(f"{path}:{node.lineno} import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and (
            node.module == "awr" or (node.module or "").startswith("awr.")
        ):
            hits.append(f"{path}:{node.lineno} from {node.module}")
    return hits


_SITECUSTOMIZE = """\
import builtins

_real_import = builtins.__import__

def _blocked_import(name, globals=None, locals=None, fromlist=(), level=0):
    root = name.split(".", 1)[0]
    if root == "awr":
        raise ImportError("AWR is offline")
    return _real_import(name, globals, locals, fromlist, level)

builtins.__import__ = _blocked_import
"""

_OFFLINE_CHILD = """\
import asyncio

import polymer_kb.config
import polymer_kb.query
import polymer_kb.sync
import polymer_kb.ingestion.pipeline
import polymer_kb.api.app
import polymer_kb.mcp.server
from fastapi.testclient import TestClient
from polymer_kb.api.app import create_app
from polymer_kb.mcp.server import create_mcp_server

health = TestClient(create_app()).get("/healthz")
assert health.status_code == 200, health.text
assert health.json()["status"] == "ok"
tools = asyncio.run(create_mcp_server().list_tools())
assert {tool.name for tool in tools} == {
    "resolve_material_entity",
    "query_structured_properties",
    "search_literature_evidence",
    "get_evidence_source",
}
print("ok")
"""
